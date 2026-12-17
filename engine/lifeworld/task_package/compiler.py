"""Compile one finite Task Package into isolated runtime projections."""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..actors.authority import (
    ActorAuthority,
    ActorAuthorityError,
    validate_actor_identifier,
)
from ..actors.constraints import validate_actor_constraints
from ..actors.model import DEFAULT_ACTOR_MODEL_PROFILE
from ..apps.kernel_protocol import AppPermissionProfile
from ..apps.package_schema import (
    AppPackageError,
    AppPackageManifest,
    load_app_package,
    load_installed_package,
    permission_profile_from_dict,
    permission_profile_from_engine_bundle,
    validate_permission_subset,
)
from ..core.business_truth import BusinessTruthError
from ..core.clock import parse_world_datetime, resolve_timezone
from ..core.events import ENGINE_VERSION
from ..kernel.projection_safety import strip_engine_internal_projection
from ..world_data import (
    resolve_world_data_pack,
    resolve_world_data_plan,
    validate_resolved_world_data_plan,
)
from ..worldgen import Persona
from .actor_scenario_schema import validate_actor_scenario
from .agent_filesystem import (
    AgentFilesystemPlan,
    resolve_composed_agent_filesystem,
)
from .authoring_quality import (
    InstructionQualityError,
    ProductDiscoverabilityError,
    validate_current_product_discoverability,
    validate_instruction,
)
from ..organization_processes import validate_organization_processes
from .content_packages import (
    LoadedContentPackage,
    content_package_root,
    resolve_content_package,
)
from .evaluation_schema import validate_evaluation
from .preflight import check_task, TASK_FIELDS, APP_FIELDS
from .input_contract import validate_product_binding
from ..verifier.truth_catalog import current_verifier_truth_catalog
from .runtime_capabilities import (
    RuntimeCapabilityContractError,
    validate_app_interfaces,
)


from .input_contract import (
    DEFAULT_AGENT_TIMEOUT_SEC as DEFAULT_AGENT_TIMEOUT_SEC,
    deadline_sentence,
    delivery_instruction,
    _validate_agent_runtime,
    _task_metadata_projection,
    _exact_fields,
    _required_fields,
    _strict_string,
)

from .environment import ResolvedEnvironment, ResolvedAppInstallation

TASK_PACKAGE_SCHEMA_ID = "lifeworld.task-package"


def _load_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AppPackageError(f"invalid Task Package JSON: {path}") from exc
    if not isinstance(value, dict):
        raise AppPackageError("Task Package manifest must be an object")
    return value


def _owned_path(root: Path, relative: str, *, file: bool = True) -> Path:
    if not relative or Path(relative).is_absolute():
        raise AppPackageError("Task Package paths must be non-empty and relative")
    root = root.resolve()
    path = (root / relative).resolve()
    if root not in path.parents:
        raise AppPackageError(f"Task Package path escapes its root: {relative}")
    exists = path.is_file() if file else path.is_dir()
    if not exists:
        raise AppPackageError(f"Task Package path does not exist: {relative}")
    return path


def _replace_persona_token(value: Any, persona_id: str) -> Any:
    if isinstance(value, str):
        return value.replace("${persona.id}", persona_id)
    if isinstance(value, list):
        return [_replace_persona_token(item, persona_id) for item in value]
    if isinstance(value, dict):
        return {
            key: _replace_persona_token(item, persona_id) for key, item in value.items()
        }
    return value


def _profile_dict(profile: AppPermissionProfile) -> dict[str, Any]:
    return {
        "app_id": profile.app_id,
        "kernel": [asdict(grant) for grant in profile.kernel],
        "peers": [asdict(grant) for grant in profile.peers],
    }


@dataclass(frozen=True)
class CompiledTaskBundles:
    root: Path
    engine: Path
    agent: Path
    verifier: Path
    lockfile: Path


@dataclass(frozen=True)
class DevelopmentSmokeBundles:
    root: Path
    engine: Path
    agent: Path
    lockfile: Path


@dataclass(frozen=True)
class ResolvedTaskPackage(ResolvedEnvironment):
    task_id: str
    instruction: str
    verifier: dict[str, Any] | None
    development_smoke_fixture: dict[str, str] | None
    verifier_truth_refs: tuple[str, ...]
    schema_id: str = TASK_PACKAGE_SCHEMA_ID
    verification_queries: dict[str, Any] = field(default_factory=dict)
    requirements: dict[str, Any] = field(default_factory=dict)

    def lock_projection(self) -> dict[str, Any]:
        if self.agent_runtime is None:
            raise AppPackageError(
                "Engine projection has no controller-only agent runtime contract"
            )
        return {
            "schema_id": self.schema_id,
            "projection": "lock",
            "task_id": self.task_id,
            "release_id": self.release_id,
            "version": self.version,
            "evaluation_mode": (
                ("none" if self.verifier == {"mode": "none"} else "formal")
                if self.verifier is not None
                else "development_smoke_fixture"
            ),
            "agent_runtime": self.agent_runtime,
            "agent_filesystem": self.agent_filesystem.lock_dict(),
            "geography": deepcopy(self.geography),
            "world_data": {
                "content_digest": self.world_data["content_digest"],
                "base_packs": self.world_data["base_packs"],
            },
            "apps": [installation.lock_dict() for installation in self.apps],
            "app_interfaces": self.app_interfaces(),
            "packages": deepcopy(self.package_lock),
            "data_plan": deepcopy(self.data_plan),
            "assembly": deepcopy(self.assembly),
            "opening": deepcopy(self.opening),
            "verification_queries": deepcopy(self.verification_queries),
            "requirements": deepcopy(self.requirements),
            "native_software": deepcopy(list(self.native_software)),
        }

    @property
    def assembly_id(self) -> str:
        return self.task_id

    def engine_projection(self) -> dict[str, Any]:
        return {
            "schema_id": self.schema_id,
            "projection": "engine",
            "task_id": self.task_id,
            **self.engine_fields(),
            "verifier_truth_refs": list(self.verifier_truth_refs),
            "verification_queries": deepcopy(self.verification_queries),
            "requirements": deepcopy(self.requirements),
        }

    def agent_projection(self) -> dict[str, Any]:
        return strip_engine_internal_projection(
            {
                "schema_id": self.schema_id,
                "projection": "agent",
                "task_id": self.task_id,
                "release_id": self.release_id,
                "version": self.version,
                "metadata": _public_task_metadata_projection(self.metadata),
                "instruction": self.instruction,
                "desktop": self.desktop,
                "apps": [
                    {
                        **installation.package.public_dict(),
                        "interfaces": list(installation.interfaces),
                        "gui_client": deepcopy(installation.gui_client),
                    }
                    for installation in self.apps
                ],
            }
        )

    def verifier_projection(self) -> dict[str, Any]:
        if self.verifier is None:
            raise AppPackageError("formal_evaluation_contract_unavailable")
        return strip_engine_internal_projection(
            {
                "schema_id": self.schema_id,
                "projection": "verifier",
                "task_id": self.task_id,
                "release_id": self.release_id,
                "version": self.version,
                "metadata": _public_task_metadata_projection(self.metadata),
                "evaluation": self.verifier,
                "packages": deepcopy(self.package_lock),
            }
        )

    def materialize(self, output_root: str | Path) -> CompiledTaskBundles:
        if self.verifier is None:
            raise AppPackageError("formal_evaluation_contract_unavailable")
        root = Path(output_root).resolve()
        engine = root / "engine"
        agent = root / "agent"
        verifier = root / "verifier"
        for directory in (engine, agent, verifier):
            directory.mkdir(parents=True, exist_ok=True)

        self.materialize_assets(engine, agent)
        (engine / "task.json").write_text(
            json.dumps(self.engine_projection(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        from .review_assets import materialize_review_source

        materialize_review_source(self.root, engine, self.task_id, self.version)
        (agent / "task.json").write_text(
            json.dumps(self.agent_projection(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (verifier / "task.json").write_text(
            json.dumps(self.verifier_projection(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        lockfile = root / "task.lock.json"
        lockfile.write_text(
            json.dumps(self.lock_projection(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return CompiledTaskBundles(root, engine, agent, verifier, lockfile)

    def materialize_development_smoke_fixture(
        self, output_root: str | Path
    ) -> DevelopmentSmokeBundles:
        """Materialize Engine+Agent only through the explicit development path."""

        if self.development_smoke_fixture is None:
            raise AppPackageError("Task Package is not a development smoke fixture")
        root = Path(output_root).resolve()
        engine = root / "engine"
        agent = root / "agent"
        for directory in (engine, agent):
            directory.mkdir(parents=True, exist_ok=True)
        self.materialize_assets(engine, agent)
        (engine / "task.json").write_text(
            json.dumps(self.engine_projection(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (agent / "task.json").write_text(
            json.dumps(self.agent_projection(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        lockfile = root / "task.lock.json"
        lockfile.write_text(
            json.dumps(self.lock_projection(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return DevelopmentSmokeBundles(root, engine, agent, lockfile)


def _resolve_app_ref(ref: str) -> AppPackageManifest:
    prefix = "app://"
    if not ref.startswith(prefix):
        raise AppPackageError("App Package ref must use app://<app-id>@<version>")
    value = ref[len(prefix) :]
    app_id, separator, version = value.partition("@")
    if not separator or not app_id or not version:
        raise AppPackageError(f"App ref must pin a version: {ref}")
    return load_installed_package(app_id, version)


def _optional_component(
    root: Path,
    value: Any,
    *,
    name: str,
) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return _load_object(_owned_path(root, value))
    if isinstance(value, dict):
        return dict(value)
    raise AppPackageError(f"{name} must be null, an object, or a relative path")


ACTOR_DECLARATION_SCHEMA_ID = "lifeworld.actors"


def _validate_actor_declaration(value: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AppPackageError("actors must be an object")
    actor_fields = {"schema_id", "principal", "members", "model_profiles"}
    _exact_fields(value, actor_fields, label="actors")
    _required_fields(value, actor_fields, label="actors")
    # One map from actor id to logical model profile, rather than a field buried
    # in each actor: the whole point is to be able to read off which model played
    # which role in a run, and that is easier to check in one place than in ten.
    model_profiles = value["model_profiles"]
    if not isinstance(model_profiles, dict):
        raise AppPackageError("actors.model_profiles must be an object")
    resolved_profiles = {
        str(key): _actor_model_profile(row, label=f"actors.model_profiles[{key!r}]")
        for key, row in sorted(model_profiles.items())
    }
    schema_id = value["schema_id"]
    if schema_id != ACTOR_DECLARATION_SCHEMA_ID:
        raise AppPackageError(
            f"actors.schema_id must be {ACTOR_DECLARATION_SCHEMA_ID!r}"
        )
    principal = deepcopy(value["principal"])
    if not isinstance(principal, dict):
        raise AppPackageError("actors.principal must be an object")
    principal_fields = {
        "actor_id",
        "strategy_mode",
        "rules",
        "preferences",
        "system_prompt",
        "persona",
        "role",
        "facts",
        "constraints",
        "objectives",
        "scenario",
        "authority",
    }
    _exact_fields(principal, principal_fields, label="actors.principal")
    _required_fields(principal, principal_fields, label="actors.principal")
    try:
        principal_actor_id = validate_actor_identifier(
            principal["actor_id"], "actors.principal.actor_id"
        )
    except ActorAuthorityError as exc:
        raise AppPackageError(str(exc)) from exc
    try:
        principal_authority = ActorAuthority.from_dict(
            principal["authority"],
            actor_id=principal_actor_id,
            label="actors.principal.authority",
        )
        principal_constraints = validate_actor_constraints(
            principal["constraints"],
            label="actors.principal.constraints",
        )
    except ActorAuthorityError as exc:
        raise AppPackageError(str(exc)) from exc
    principal["authority"] = principal_authority.as_dict()
    principal["constraints"] = principal_constraints
    principal["scenario"] = validate_actor_scenario(principal["scenario"])
    from ..actors.role_contracts import validate_principal_authority

    validate_principal_authority(
        principal_authority,
        actor_id=principal_actor_id,
        actions=principal["scenario"]["business_actions"],
        observations=principal["scenario"]["package_observations"],
    )
    members = value["members"]
    declared_ids = {principal_actor_id} | {
        str((row or {}).get("actor_id"))
        for row in (members if isinstance(members, list) else [])
        if isinstance(row, dict)
    }
    unknown_profiles = sorted(set(resolved_profiles) - declared_ids)
    if unknown_profiles:
        raise AppPackageError(
            f"actors.model_profiles names undeclared actors: {unknown_profiles}"
        )
    if not isinstance(members, list):
        raise AppPackageError("actors.members must be a list")
    seen: set[str] = set()
    for index, member in enumerate(members):
        if not isinstance(member, dict):
            raise AppPackageError("each actor member must be an object")
        member_fields = {
            "actor_id",
            "kind",
            "display_name",
            "attributes",
            "projection",
            "policy",
            "source_id",
            "authority",
            "constraints",
        }
        _exact_fields(
            member,
            member_fields,
            label=f"actors.members[{index}]",
        )
        _required_fields(
            member,
            member_fields,
            label=f"actors.members[{index}]",
        )
        try:
            actor_id = validate_actor_identifier(
                member["actor_id"], f"actors.members[{index}].actor_id"
            )
            validate_actor_identifier(member["kind"], f"{actor_id}.kind")
        except ActorAuthorityError as exc:
            raise AppPackageError(str(exc)) from exc
        _strict_string(member["display_name"], label=f"{actor_id}.display_name")
        _strict_string(member["source_id"], label=f"{actor_id}.source_id")
        if actor_id in seen:
            raise AppPackageError(f"duplicate actor member: {actor_id}")
        seen.add(actor_id)
        if not isinstance(member["attributes"], dict):
            raise AppPackageError(f"{actor_id}: attributes must be an object")
        try:
            member_authority = ActorAuthority.from_dict(
                member["authority"],
                actor_id=actor_id,
                label=f"{actor_id}.authority",
            )
            member_constraints = validate_actor_constraints(
                member["constraints"],
                label=f"{actor_id}.constraints",
            )
        except ActorAuthorityError as exc:
            raise AppPackageError(str(exc)) from exc
        member["authority"] = member_authority.as_dict()
        member["constraints"] = member_constraints
        projection = member["projection"]
        if not isinstance(projection, dict):
            raise AppPackageError(f"{actor_id}: projection must be an object")
        projection_fields = {
            "subject_refs",
            "area_refs",
            "jurisdiction_refs",
            "organization_refs",
            "institution_refs",
            "route_refs",
            "resource_patterns",
            "allow_public",
            "allowed_fields",
            "denied_fields",
        }
        _exact_fields(projection, projection_fields, label=f"{actor_id} projection")
        _required_fields(projection, projection_fields, label=f"{actor_id} projection")
        for field_name in projection_fields - {"allow_public"}:
            rows = projection[field_name]
            if (
                not isinstance(rows, list)
                or not all(isinstance(item, str) and item for item in rows)
                or len(rows) != len(set(rows))
            ):
                raise AppPackageError(
                    f"{actor_id}: projection.{field_name} must contain "
                    "unique non-empty strings"
                )
        if not isinstance(projection["allow_public"], bool):
            raise AppPackageError(
                f"{actor_id}: projection.allow_public must be a boolean"
            )
        policy = member["policy"]
        if not isinstance(policy, dict):
            raise AppPackageError(f"{actor_id}: policy must be an object")
        if "type" not in policy:
            raise AppPackageError(f"{actor_id}: policy is missing type")
        policy_type = policy["type"]
        if policy_type == "llm_service":
            _exact_fields(
                policy,
                {
                    "type",
                    "system_prompt",
                    "role",
                    "facts",
                    "objectives",
                    "scenario",
                    "persona",
                },
                label=f"{actor_id} policy",
            )
            _required_fields(
                policy,
                {
                    "type",
                    "system_prompt",
                    "role",
                    "facts",
                    "objectives",
                    "scenario",
                    "persona",
                },
                label=f"{actor_id} policy",
            )
            policy["scenario"] = validate_actor_scenario(policy["scenario"])
        elif policy_type == "rule_based_service":
            _exact_fields(policy, {"type", "rules"}, label=f"{actor_id} policy")
            _required_fields(policy, {"type", "rules"}, label=f"{actor_id} policy")
            rules = policy["rules"]
            if not isinstance(rules, list) or not all(
                isinstance(rule, dict) for rule in rules
            ):
                raise AppPackageError(f"{actor_id}: policy.rules must be objects")
            for rule in rules:
                _exact_fields(
                    rule,
                    {"keywords", "body", "subject", "delivery_delay_sec"},
                    label=f"{actor_id} policy rule",
                )
                _required_fields(
                    rule,
                    {"keywords", "body", "subject", "delivery_delay_sec"},
                    label=f"{actor_id} policy rule",
                )
                keywords = rule["keywords"]
                if (
                    not isinstance(keywords, list)
                    or not all(isinstance(item, str) and item for item in keywords)
                    or len(keywords) != len(set(keywords))
                ):
                    raise AppPackageError(
                        f"{actor_id}: rule keywords must contain unique strings"
                    )
                _strict_string(rule["body"], label=f"{actor_id} policy rule body")
                subject = rule["subject"]
                if not isinstance(subject, str) or subject != subject.strip():
                    raise AppPackageError(
                        f"{actor_id}: rule subject must be canonical text"
                    )
                if "delivery_delay_sec" not in rule:
                    raise AppPackageError(
                        f"{actor_id}: rule delivery_delay_sec must be declared"
                    )
                delay = rule["delivery_delay_sec"]
                if (
                    not isinstance(delay, int)
                    or isinstance(delay, bool)
                    or not 0 <= delay <= 86400
                ):
                    raise AppPackageError(
                        f"{actor_id}: rule delivery_delay_sec must be non-negative"
                    )
        else:
            raise AppPackageError(
                f"{actor_id}: unsupported actor policy {policy_type!r}"
            )
    result = dict(value)
    result["schema_id"] = ACTOR_DECLARATION_SCHEMA_ID
    result["principal"] = dict(principal)
    result["members"] = [dict(member) for member in members]
    result["model_profiles"] = resolved_profiles
    return result


def _public_task_metadata_projection(value: Any) -> dict[str, str]:
    metadata = _task_metadata_projection(value)
    return {field_name: metadata[field_name] for field_name in ("difficulty",)}


def _strict_string_list(value: Any, *, label: str) -> list[str]:
    if not isinstance(value, list):
        raise AppPackageError(f"{label} must be a list")
    result = [
        _strict_string(item, label=f"{label}[{index}]")
        for index, item in enumerate(value)
    ]
    if len(result) != len(set(result)):
        raise AppPackageError(f"{label} cannot contain duplicates")
    return result


def _string_list(value: Any, *, label: str) -> list[str]:
    rows = value or []
    if not isinstance(rows, list) or not all(
        isinstance(item, str) and item.strip() for item in rows
    ):
        raise AppPackageError(f"{label} must contain non-empty strings")
    result = [item.strip() for item in rows]
    if len(set(result)) != len(result):
        raise AppPackageError(f"{label} cannot contain duplicates")
    return result


def _overlay_entity_ids(
    overlays: list[dict[str, Any]],
) -> tuple[set[str], set[str], dict[str, set[str]]]:
    organizations: set[str] = set()
    institutions: set[str] = set()
    institution_operators: dict[str, set[str]] = {}
    for overlay in overlays:
        for operation in overlay.get("operations") or []:
            if not isinstance(operation, dict):
                continue
            data = operation.get("data") or {}
            if not isinstance(data, dict):
                continue
            collection = operation.get("collection")
            if collection == "organizations" and data.get("organization_id"):
                organizations.add(str(data["organization_id"]))
            elif collection == "institutions" and data.get("institution_id"):
                institution_id = str(data["institution_id"])
                institutions.add(institution_id)
                institution_operators[institution_id] = {
                    str(item) for item in data.get("operator_refs") or []
                }
    return organizations, institutions, institution_operators


def _organization_kinds(overlays: list[dict[str, Any]]) -> set[str]:
    kinds: set[str] = set()
    for overlay in overlays:
        for operation in overlay.get("operations") or []:
            if (
                not isinstance(operation, dict)
                or operation.get("collection") != "organizations"
            ):
                continue
            data = operation.get("data") or {}
            if isinstance(data, dict) and str(data.get("kind", "")).strip():
                kinds.add(str(data["kind"]).strip())
    return kinds


def _base_entity_catalog(
    rows: list[dict[str, Any]],
) -> tuple[set[str], set[str], dict[str, set[str]], set[str]]:
    overlays: list[dict[str, Any]] = []
    for row in rows:
        loaded = resolve_world_data_pack(str(row.get("ref", "")))
        operations, _dynamics = loaded.load_operations(row.get("selectors") or {})
        overlays.append({"operations": operations})
    organizations, institutions, institution_operators = _overlay_entity_ids(overlays)
    return (
        organizations,
        institutions,
        institution_operators,
        _organization_kinds(overlays),
    )


def _provider_scope(
    value: Any,
    *,
    app_id: str,
    organization_ids: set[str],
    organization_kinds: set[str],
    institution_ids: set[str],
) -> dict[str, list[str]]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise AppPackageError(f"{app_id}.binding.provider_scope must be an object")
    _exact_fields(
        value,
        {"organization_refs", "organization_kinds", "institution_refs"},
        label=f"{app_id}.binding.provider_scope",
    )
    organization_refs = _string_list(
        value.get("organization_refs"),
        label=f"{app_id}.binding.provider_scope.organization_refs",
    )
    kinds = _string_list(
        value.get("organization_kinds"),
        label=f"{app_id}.binding.provider_scope.organization_kinds",
    )
    institution_refs = _string_list(
        value.get("institution_refs"),
        label=f"{app_id}.binding.provider_scope.institution_refs",
    )
    unknown_organizations = sorted(set(organization_refs) - organization_ids)
    unknown_kinds = sorted(set(kinds) - organization_kinds)
    unknown_institutions = sorted(set(institution_refs) - institution_ids)
    if unknown_organizations:
        raise AppPackageError(
            f"{app_id} provider_scope has unknown organizations: "
            f"{unknown_organizations}"
        )
    if unknown_kinds:
        raise AppPackageError(
            f"{app_id} provider_scope has unknown organization kinds: {unknown_kinds}"
        )
    if unknown_institutions:
        raise AppPackageError(
            f"{app_id} provider_scope has unknown institutions: {unknown_institutions}"
        )
    return {
        "organization_refs": organization_refs,
        "organization_kinds": kinds,
        "institution_refs": institution_refs,
    }


def _resolve_apps(
    *,
    root: Path,
    rows: Any,
    persona: Persona,
    organization_ids: set[str],
    organization_kinds: set[str],
    institution_ids: set[str],
    institution_operators: dict[str, set[str]],
) -> tuple[tuple[ResolvedAppInstallation, ...], set[str]]:
    if not isinstance(rows, list):
        raise AppPackageError("Task Package apps must be a list")
    from ..apps.client_delivery import select_client

    installations: list[ResolvedAppInstallation] = []
    installed_ids: set[str] = set()
    installed_domains: set[str] = set()
    installed_refs: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise AppPackageError("Task App Package installations must be objects")
        _exact_fields(
            row,
            APP_FIELDS,
            label="Task App Package installation",
        )
        ref = str(row.get("ref", "")).strip()
        if not ref.startswith("app://"):
            raise AppPackageError(
                "Task Package App refs must use app://<app-id>@<version>"
            )
        from ..composition.apps import install_identity

        package = install_identity(_resolve_app_ref(ref), row.get("deployment"))
        try:
            interfaces = tuple(
                validate_app_interfaces(
                    row.get("interfaces"), label=f"{ref}.interfaces"
                )
            )
        except RuntimeCapabilityContractError as exc:
            raise AppPackageError(str(exc)) from exc
        if not set(interfaces).issubset(package.supported_interfaces):
            raise AppPackageError(
                f"{ref}: selected interfaces {list(interfaces)} exceed implemented interfaces {list(package.supported_interfaces)}"
            )
        if package.app_id in installed_ids:
            raise AppPackageError(
                f"duplicate App Package installation: {package.app_id}"
            )
        domain = package.domain.lower().rstrip(".")
        if domain in installed_domains:
            raise AppPackageError("duplicate App installation domain: " + domain)
        installed_domains.add(domain)
        installed_ids.add(package.app_id)
        installed_refs.add(ref)

        grants = _replace_persona_token(row.get("grants") or {}, persona.persona_id)
        permissions = permission_profile_from_dict(package.app_id, grants)
        validate_permission_subset(permissions, package.requested_permissions)

        initial_state = (
            _optional_component(
                root, row.get("initial_state"), name=f"{package.app_id}.initial_state"
            )
            or {}
        )
        binding = row.get("binding") or {}
        if not isinstance(binding, dict):
            raise AppPackageError(f"{package.app_id}.binding must be an object")
        _exact_fields(
            binding,
            {
                "operator_ref",
                "institution_refs",
                "provider_scope",
                "configuration",
                "instance_refs",
                "service_bindings",
            },
            label=f"{package.app_id}.binding",
        )
        operator_ref = str(binding.get("operator_ref", "")).strip()
        if operator_ref and operator_ref not in organization_ids:
            raise AppPackageError(
                f"{package.app_id} binds unknown operator {operator_ref!r}"
            )
        bound_institutions = _string_list(
            binding.get("institution_refs"),
            label=f"{package.app_id}.binding.institution_refs",
        )
        unknown_institutions = sorted(set(bound_institutions) - institution_ids)
        if unknown_institutions:
            raise AppPackageError(
                f"{package.app_id} binds unknown institutions: {unknown_institutions}"
            )
        if operator_ref:
            mismatched = sorted(
                institution_id
                for institution_id in bound_institutions
                if operator_ref not in institution_operators.get(institution_id, set())
            )
            if mismatched:
                raise AppPackageError(
                    f"{package.app_id} binds institutions not operated by "
                    f"{operator_ref!r}: {mismatched}"
                )
        mode = package.operating_model
        validate_product_binding(
            package.app_id,
            mode,
            {
                "operator_ref": operator_ref,
                "institution_refs": bound_institutions,
                "provider_scope": binding.get("provider_scope"),
            },
        )
        provider_scope = _provider_scope(
            binding.get("provider_scope"),
            app_id=package.app_id,
            organization_ids=organization_ids,
            organization_kinds=organization_kinds,
            institution_ids=institution_ids,
        )
        configuration = binding.get("configuration") or {}
        if not isinstance(configuration, dict):
            raise AppPackageError(
                f"{package.app_id}.binding.configuration must be an object"
            )
        from ..authoring.schema import validate_value

        validate_value(
            configuration,
            package.configuration_schema,
            path=f"{package.app_id}/binding/configuration",
        )
        canonical_binding = {
            "mode": mode,
            "operator_ref": operator_ref,
            "institution_refs": bound_institutions,
            "provider_scope": provider_scope,
            "configuration": deepcopy(configuration),
            "service_bindings": deepcopy(binding.get("service_bindings", {})),
            "instance_refs": _string_list(
                binding.get("instance_refs"),
                label=f"{package.app_id}.binding.instance_refs",
            ),
        }
        installations.append(
            ResolvedAppInstallation(
                package,
                permissions,
                dict(initial_state),
                interfaces,
                canonical_binding,
                select_client(package, interfaces, row.get("gui_client")),
                _signed_in(row, label=package.app_id),
            )
        )
    return tuple(installations), installed_refs


def _signed_in(row: dict[str, Any], *, label: str) -> bool:
    """I-19 browser sign-in policy of one installation (absent: signed in)."""
    value = row.get("signed_in", True)
    if type(value) is not bool:
        raise AppPackageError(f"{label}.signed_in must be a boolean")
    if value is False and "gui" not in (row.get("interfaces") or ()):
        raise AppPackageError(f"{label}.signed_in applies only to GUI websites")
    return value


#: Profile names become environment-variable segments in the Engine, so they stay
#: to the same conservative alphabet the runtime accepts.
_ACTOR_MODEL_PROFILE = re.compile(r"[a-z][a-z0-9-]{0,31}")


def _actor_model_profile(value: Any, *, label: str) -> str:
    """Validate one actor's declared model profile name.

    A name, not a configuration: the Task says which logical model plays this
    actor, and the controller decides what that resolves to. Absent means the
    default profile, which is what a single-model world uses.
    """
    if value is None:
        return DEFAULT_ACTOR_MODEL_PROFILE
    if not isinstance(value, str) or not _ACTOR_MODEL_PROFILE.fullmatch(value):
        raise AppPackageError(
            f"{label} must be a lowercase profile name like 'default' or 'budget'"
        )
    return value


def resolve_persona_selection(value, *, label):
    if not isinstance(value, dict) or set(value) != {"ref", "content_digest"}:
        raise AppPackageError(
            f"{label} requires ref and content_digest of an exact Persona publication"
        )
    package = resolve_content_package(value["ref"], expected_kind="persona")
    if value["content_digest"] != package.content_digest:
        raise AppPackageError(
            f"{label}: Persona content_digest differs from selected publication"
        )
    return package


def _business_action_payloads(value, *, include_missing=False):
    """Yield stable locations for principal and service runtime payloads."""
    actors = value.get("actors") if isinstance(value, dict) else None
    if not isinstance(actors, dict):
        return
    instances = actors.get("instances", [])
    bindings = [("principal", actors.get("principal"))]
    if isinstance(instances, list):
        bindings.extend(enumerate(instances))
    for position, instance in bindings:
        if not isinstance(instance, dict):
            continue
        config = instance.get("config")
        if not isinstance(config, dict):
            continue
        scenario = config.get("scenario")
        if not isinstance(scenario, dict):
            continue
        actions = scenario.get("business_actions")
        if not isinstance(actions, list):
            continue
        for index, action in enumerate(actions):
            if isinstance(action, dict) and (include_missing or "payload" in action):
                yield (position, index), action


def _detach_business_action_payloads(value):
    """Remove business_action payloads before assembly reference resolution.

    `{"$ref": "input.<field>"}` inside such a payload names the argument the
    model supplies at call time; it is resolved by the Actor runtime against
    {"input", "actor"}. The assembly resolver would reject it as an unknown
    exported instance value, so the payloads travel around that pass and are
    restored unchanged afterwards.
    """
    deferred = {}
    for key, action in _business_action_payloads(value):
        deferred[key] = action.pop("payload")
    return value, deferred


def _reattach_business_action_payloads(value, deferred):
    """Restore the payloads detached before assembly resolution."""
    if not deferred:
        return
    restored = 0
    for key, action in _business_action_payloads(value, include_missing=True):
        if key in deferred:
            action["payload"] = deferred[key]
            restored += 1
    if restored != len(deferred):
        raise AppPackageError(
            "Actor business_action payloads were lost during assembly resolution"
        )


def _resolve_actors(
    *,
    declaration: Any,
    persona_package: LoadedContentPackage,
    persona_id: str,
    organization_packages: tuple[LoadedContentPackage, ...],
) -> tuple[dict[str, Any], tuple[LoadedContentPackage, ...], list[dict[str, Any]]]:
    if not isinstance(declaration, dict):
        raise AppPackageError("Task Package actors must be an object")
    from .persona_schema import (
        selected_personal_facts,
        strategy_prompt,
        validate_projection_ceiling,
    )
    from ..actors.role_contracts import validate_principal_authority

    actor_fields = {"principal", "instances"}
    _exact_fields(
        declaration,
        actor_fields,
        label="Task actors; standalone Actor packages are removed",
    )
    _required_fields(declaration, actor_fields, label="Task actors")
    principal = declaration["principal"]
    if not isinstance(principal, dict):
        raise AppPackageError("actors.principal must be an object")
    _exact_fields(
        principal,
        {"config", "persona_fields", "model_profile"},
        label="actors.principal",
    )
    _required_fields(principal, {"config", "persona_fields"}, label="actors.principal")
    principal_declared_profile = _actor_model_profile(
        principal.get("model_profile"), label="actors.principal.model_profile"
    )
    principal_config = deepcopy(principal["config"])
    if not isinstance(principal_config, dict):
        raise AppPackageError("actors.principal.config must be an object")
    if {"persona", "preferences"} & set(principal_config):
        raise AppPackageError(
            "Persona facts and preferences come from the selected Persona, not actors.principal.config"
        )
    principal_data = persona_package.component("persona", required=True)
    principal_config["persona"] = selected_personal_facts(
        principal_data, principal["persona_fields"]
    )
    principal_config["preferences"] = deepcopy(
        principal_config["persona"].get("preferences", {})
    )
    principal_config["system_prompt"] = (
        strategy_prompt(persona_package.manifest["strategy"], role="principal")
        + "\n"
        + principal_config.get("system_prompt", "")
    ).strip()
    actor_packages = []
    people_by_id = {principal_data["persona_id"]: principal_data}
    principal_config["strategy_mode"] = persona_package.manifest["strategy"][
        "decision_mode"
    ]
    principal_config["rules"] = deepcopy(persona_package.manifest["strategy"]["rules"])
    principal_config["actor_id"] = persona_id
    principal_config["scenario"] = validate_actor_scenario(principal_config["scenario"])
    if (
        principal_config["strategy_mode"] != "llm"
        and principal_config["scenario"]["business_actions"]
    ):
        raise AppPackageError("Principal business actions require an LLM strategy")
    try:
        principal_authority = ActorAuthority.from_dict(
            principal_config["authority"],
            actor_id=persona_id,
            label="actors.principal.authority",
        )
        validate_principal_authority(
            principal_authority,
            actor_id=persona_id,
            actions=principal_config["scenario"]["business_actions"],
            observations=principal_config["scenario"]["package_observations"],
        )
        principal_config["authority"] = principal_authority.as_dict()
        principal_config["constraints"] = validate_actor_constraints(
            principal_config["constraints"],
            label="actors.principal.constraints",
        )
    except ActorAuthorityError as exc:
        raise AppPackageError(str(exc)) from exc

    roles: dict[str, tuple[LoadedContentPackage, dict[str, Any]]] = {}
    for organization in organization_packages:
        overlay = organization.component("world_overlay", required=True)
        assert overlay is not None
        package_organization_ids, _, _ = _overlay_entity_ids(
            [
                {
                    "operations": [
                        row
                        for row in overlay.get("operations", [])
                        if row["operation"] == "add"
                    ]
                }
            ]
        )
        private_collection_names = set(organization.manifest.get("data_views", {}))

        actor_roles = (
            organization.manifest["actor_roles"]
            if "actor_roles" in organization.manifest
            else []
        )
        if not isinstance(actor_roles, list):
            raise AppPackageError(
                f"{organization.reference}.actor_roles must be a list"
            )
        for role in actor_roles:
            key = (
                f"organization-instance:{organization.instance_id}#{role['role_id']}"
                if getattr(organization, "instance_id", "")
                else f"{organization.reference}#{role['role_id']}"
            )
            role_attributes = role["default_attributes"]
            if not isinstance(role_attributes, dict):
                raise AppPackageError(f"{key}.default_attributes must be an object")
            role_organization = _strict_string(
                role_attributes["organization_ref"],
                label=f"{key}.default_attributes.organization_ref",
            )
            if role_organization not in package_organization_ids:
                raise AppPackageError(
                    f"{key} must bind an Organization owned by its package"
                )
            role_private_collections = set(
                _strict_string_list(
                    (
                        role_attributes["private_data_collections"]
                        if "private_data_collections" in role_attributes
                        else []
                    ),
                    label=f"{key}.private_data_collections",
                )
            )
            if not role_private_collections <= private_collection_names:
                raise AppPackageError(
                    f"{key} grants undeclared Organization private collections"
                )

            if key in roles:
                raise AppPackageError(f"duplicate Organization actor role: {key}")
            roles[key] = (organization, role)
    instances = declaration["instances"]
    if not isinstance(instances, list):
        raise AppPackageError("actors.instances must be a list")
    # Collected as one map so a reader can see which model played which role
    # without walking every actor. The principal is always present; an actor that
    # named nothing gets the default.
    actor_model_profiles: dict[str, str] = {persona_id: principal_declared_profile}
    members: list[dict[str, Any]] = []
    instance_locks: list[dict[str, Any]] = []
    seen_ids: set[str] = {persona_id}
    for row in instances:
        if not isinstance(row, dict):
            raise AppPackageError("Actor instances must be objects")
        _exact_fields(
            row,
            {
                "actor_id",
                "role_ref",
                "persona",
                "persona_fields",
                "kind",
                "display_name",
                "attributes",
                "projection",
                "config",
                "model_profile",
                "source_id",
                "authority",
                "constraints",
            },
            label="Actor instance",
        )
        required_instance_fields = {
            "actor_id",
            "role_ref",
            "persona",
            "persona_fields",
            "kind",
            "display_name",
            "attributes",
            "config",
            "source_id",
            "authority",
            "constraints",
        }
        _required_fields(row, required_instance_fields, label="Actor instance")
        try:
            actor_id = validate_actor_identifier(
                row["actor_id"], "Actor instance.actor_id"
            )
            kind = validate_actor_identifier(row["kind"], f"{actor_id}.kind")
        except ActorAuthorityError as exc:
            raise AppPackageError(str(exc)) from exc
        role_ref = _strict_string(row["role_ref"], label=f"{actor_id}.role_ref")
        inline_mailhub_contact = role_ref == "task:mailhub-contact"
        if inline_mailhub_contact:
            raw_person = row["persona"]
            if (
                not isinstance(raw_person, dict)
                or raw_person.get("inline") is not True
                or not isinstance(raw_person.get("persona_id"), str)
                or not raw_person["persona_id"].strip()
                or not isinstance(raw_person.get("identity"), dict)
                or not isinstance(raw_person["identity"].get("name"), str)
                or not raw_person["identity"]["name"].strip()
            ):
                raise AppPackageError(
                    f"{actor_id}.persona must be a valid inline correspondent persona"
                )
            personal_data = {
                "persona_id": raw_person["persona_id"].strip(),
                "identity": deepcopy(raw_person["identity"]),
            }
            person = None
        else:
            person = resolve_persona_selection(
                row["persona"], label=f"{actor_id}.persona"
            )
            personal_data = person.component("persona", required=True)
        prior_person = people_by_id.get(personal_data["persona_id"])
        if prior_person is not None and prior_person != personal_data:
            raise AppPackageError(
                f"Persona publications disagree on the same subject: {personal_data['persona_id']}"
            )
        people_by_id[personal_data["persona_id"]] = personal_data
        if person is not None:
            actor_packages.append(person)
        _strict_string(row["display_name"], label=f"{actor_id}.display_name")
        _strict_string(row["source_id"], label=f"{actor_id}.source_id")
        if actor_id in seen_ids:
            raise AppPackageError(
                f"Actor instance ID is missing or duplicate: {actor_id!r}"
            )
        seen_ids.add(actor_id)
        actor_model_profiles[actor_id] = _actor_model_profile(
            row.get("model_profile"), label=f"{actor_id}.model_profile"
        )
        if inline_mailhub_contact:
            contact_email = str((row.get("attributes") or {}).get("email") or "").strip().lower()
            if not contact_email or "@" not in contact_email:
                raise AppPackageError(
                    f"{actor_id}.attributes.email must be a valid email address"
                )
            contact_subject_ref = (
                "mailhub_addr:"
                + hashlib.sha256(contact_email.encode("utf-8")).hexdigest()[:24]
            )
            role = {
                "role_id": "mailhub-contact",
                "actor_kinds": ["contact"],
                "authority_ceiling": {
                    "capabilities": [
                        {
                            "capability": "mailhub.deliver_npc_reply",
                            "resource_scope": ["plugin:mailhub"],
                        },
                        {
                            "capability": "mailhub.read_npc_correspondence",
                            "resource_scope": ["plugin:mailhub"],
                        },
                    ],
                    "fulfillment_modes": ["keeps_promises"],
                    "outcome_ids": ["send_message", "no_message"],
                },
                "default_attributes": {
                    "private_data_collections": [],
                },
                "default_projection": {
                    "subject_refs": [actor_id, contact_subject_ref],
                    "area_refs": [],
                    "jurisdiction_refs": [],
                    "organization_refs": [],
                    "institution_refs": [],
                    "route_refs": [],
                    "resource_patterns": [],
                    "allow_public": False,
                    "allowed_fields": [],
                    "denied_fields": ["credentials", "verifier", "internal_state"],
                },
            }
            policy_type = "llm_service"
        else:
            role_entry = roles.get(role_ref)
            if role_entry is None:
                raise AppPackageError(
                    f"Actor instance references unknown role: {role_ref}"
                )
            _, role = role_entry
            policy_type = (
                "llm_service"
                if person.manifest["strategy"]["decision_mode"] == "llm"
                else "rule_based_service"
            )
        if kind not in _strict_string_list(
            role["actor_kinds"], label=f"{role_ref}.actor_kinds"
        ):
            raise AppPackageError(f"{role_ref} does not allow actor kind {kind!r}")
        try:
            authority = ActorAuthority.from_dict(
                row["authority"],
                actor_id=actor_id,
                label=f"{actor_id}.authority",
            )
            constraints = validate_actor_constraints(
                row["constraints"],
                label=f"{actor_id}.constraints",
            )
        except ActorAuthorityError as exc:
            raise AppPackageError(str(exc)) from exc
        role_attributes = deepcopy(role["default_attributes"])
        instance_attributes = deepcopy(row["attributes"])
        if not isinstance(role_attributes, dict):
            raise AppPackageError(f"{role_ref}.default_attributes must be an object")
        if not isinstance(instance_attributes, dict):
            raise AppPackageError(f"{actor_id}.attributes must be an object")
        if inline_mailhub_contact:
            role_organization = ""
            requested_organization = str(
                instance_attributes.get("organization_ref", "")
            ).strip()
        else:
            role_organization = _strict_string(
                role_attributes["organization_ref"],
                label=f"{role_ref}.default_attributes.organization_ref",
            )
            requested_organization = (
                _strict_string(
                    instance_attributes["organization_ref"],
                    label=f"{actor_id}.attributes.organization_ref",
                )
                if "organization_ref" in instance_attributes
                else role_organization
            )
        if role_organization and requested_organization != role_organization:
            raise AppPackageError(
                f"{actor_id} cannot override its Organization role tenant"
            )
        role_private_collections = set(
            _strict_string_list(
                (
                    role_attributes["private_data_collections"]
                    if "private_data_collections" in role_attributes
                    else []
                ),
                label=f"{role_ref}.private_data_collections",
            )
        )
        requested_private_collections = (
            set(
                _strict_string_list(
                    instance_attributes["private_data_collections"],
                    label=f"{actor_id}.private_data_collections",
                )
            )
            if "private_data_collections" in instance_attributes
            else set(role_private_collections)
        )
        if not requested_private_collections <= role_private_collections:
            raise AppPackageError(
                f"{actor_id} private data collections exceed its role grant"
            )
        attributes = {
            **role_attributes,
            **instance_attributes,
            "organization_role_id": role["role_id"],
            "private_data_collections": sorted(requested_private_collections),
        }
        if role_organization:
            attributes["organization_ref"] = role_organization
        else:
            attributes.pop("organization_ref", None)
        if "availability" in attributes:
            from ..actors.availability import schedule

            try:
                schedule(attributes["availability"])
            except ValueError as exc:
                raise AppPackageError(f"{actor_id}: {exc}") from exc
        from ..actors.role_contracts import validate_service_role_authority

        try:
            validate_service_role_authority(
                authority,
                actor_id=actor_id,
                ceiling=role["authority_ceiling"],
                actions=row["config"].get("scenario", {}).get("business_actions", []),
                observations=attributes.get("package_observations", []),
            )
        except ActorAuthorityError as exc:
            raise AppPackageError(str(exc)) from exc
        role_projection = role["default_projection"]
        if not isinstance(role_projection, dict):
            raise AppPackageError(f"{role_ref}.default_projection must be an object")
        instance_projection = row["projection"] if "projection" in row else {}
        if not isinstance(instance_projection, dict):
            raise AppPackageError(f"{actor_id}.projection must be an object")
        projection = {
            **deepcopy(role_projection),
            **deepcopy(instance_projection),
        }
        validate_projection_ceiling(
            projection,
            role_projection,
            actor_id=actor_id,
            organization_ref=role_organization,
        )
        attributes["persona_id"] = personal_data["persona_id"]
        attributes["persona_name"] = personal_data["identity"]["name"]
        attributes["persona_ref"] = (
            person.reference if person is not None else "inline:" + personal_data["persona_id"]
        )
        config = deepcopy(row["config"])
        if not isinstance(config, dict):
            raise AppPackageError(f"{actor_id}.config must be an object")
        if policy_type == "llm_service":
            config_fields = {
                "system_prompt",
                "role",
                "facts",
                "objectives",
                "scenario",
            }
            _exact_fields(
                config,
                config_fields,
                label=f"{actor_id}.config",
            )
            _required_fields(
                config,
                config_fields,
                label=f"{actor_id}.config",
            )
            if person is not None:
                config["system_prompt"] = (
                    strategy_prompt(person.manifest["strategy"], role="service")
                    + "\n"
                    + config["system_prompt"]
                ).strip()
            else:
                config["system_prompt"] = _strict_string(
                    config["system_prompt"], label=f"{actor_id}.config.system_prompt"
                )
            resolved_policy = {
                "type": "llm_service",
                **deepcopy(config),
                "persona": selected_personal_facts(
                    personal_data, row["persona_fields"]
                ),
            }
            resolved_policy["scenario"] = validate_actor_scenario(
                resolved_policy["scenario"]
            )
            if inline_mailhub_contact:
                if resolved_policy["scenario"]["dialogue_policy"]["max_turns"] > 6:
                    raise AppPackageError(
                        f"{actor_id}: controlled task:mailhub-contact NPC max_turns must be <= 6"
                    )
            from ..actors.business_actions import validate_action_authority

            validate_action_authority(
                resolved_policy["scenario"]["business_actions"], authority
            )
        else:
            _exact_fields(
                config,
                set(),
                label=f"{actor_id}.config; deterministic behavior belongs in Persona.strategy.rules",
            )
            resolved_policy = {
                "type": "rule_based_service",
                "rules": deepcopy(person.manifest["strategy"]["rules"]),
            }
        members.append(
            {
                "actor_id": actor_id,
                "kind": kind,
                "display_name": row["display_name"],
                "attributes": attributes,
                "projection": projection,
                "policy": resolved_policy,
                "source_id": row["source_id"],
                "authority": authority.as_dict(),
                "constraints": constraints,
            }
        )
        instance_locks.append(
            {
                "actor_id": actor_id,
                "role_ref": role_ref,
                "persona": (
                    person.lock_dict()
                    if person is not None
                    else {"inline": True, "persona_id": personal_data["persona_id"]}
                ),
            }
        )
    resolved = _validate_actor_declaration(
        {
            "schema_id": ACTOR_DECLARATION_SCHEMA_ID,
            "principal": principal_config,
            "members": members,
            "model_profiles": actor_model_profiles,
        }
    )
    unique_personas = {p.reference: p for p in actor_packages}
    return resolved, tuple(unique_personas.values()), instance_locks


def _resolve_verifier(
    root: Path, value: Any, *, task_id: str, references=None
) -> dict[str, Any]:
    if type(value) is not dict:
        raise AppPackageError("Task Package requires an external verifier declaration")
    if value == {"mode": "none"}:
        return {"mode": "none"}
    _exact_fields(value, {"runner_ref", "evaluation"}, label="Task verifier")
    runner_ref = value.get("runner_ref")
    if type(runner_ref) is not str or runner_ref != runner_ref.strip():
        raise AppPackageError("verifier.runner_ref must be a canonical string")
    if not runner_ref.startswith("verifier://") or "@" not in runner_ref.removeprefix(
        "verifier://"
    ):
        raise AppPackageError("verifier.runner_ref must pin verifier://<id>@<version>")
    evaluation = _optional_component(
        root, value.get("evaluation"), name="verifier.evaluation"
    )
    if evaluation is None:
        raise AppPackageError("verifier.evaluation is required")
    if references is not None:
        from ..composition.values import resolve

        evaluation = resolve(evaluation, references)
    catalog = current_verifier_truth_catalog()
    evaluation = validate_evaluation(
        evaluation,
        catalog=catalog,
    )
    from ..verifier.record_contract import selection_order

    selection_order(
        {row["id"]: row["record"] for row in evaluation["truths"] if "record" in row}
    )
    selected = {row["truth_ref"] for row in evaluation["truths"] if "truth_ref" in row}
    truth_refs = tuple(
        row.truth_ref for row in catalog.truths if row.truth_ref in selected
    )
    return {
        "runner_ref": runner_ref,
        "evaluation": evaluation,
        "truth_refs": truth_refs,
    }


def _resolve_development_smoke_fixture(value: Any) -> dict[str, str]:
    if type(value) is not dict:
        raise AppPackageError("development_smoke_fixture must be an exact object")
    _exact_fields(value, {"fixture_ref"}, label="development_smoke_fixture")
    if value["fixture_ref"] != "development-smoke://engine-agent-integration":
        raise AppPackageError("development_smoke_fixture.fixture_ref is not current")
    return {"fixture_ref": value["fixture_ref"]}


def check_clock_origins(instances, *, opening_starts_at, world_epoch) -> None:
    """Every parameter declared clock_basis=world_origin must be the World origin.

    The World clock counts SDK seconds from opening.starts_at when the Task has
    an opening, otherwise from world.epoch (as the World builder constructs it).
    A package that adds those seconds to its own configured origin computes a
    wrong civil date if the two differ -- e.g. the handoff time configured as
    the origin of a multi-year opening, which surfaced only when a real share
    with a valid future expiry was rejected as already past.
    """
    origin_text = opening_starts_at or world_epoch
    origin = parse_world_datetime(origin_text, label="world clock origin")
    for package in instances:
        for key, value in sorted(getattr(package, "clock_origins", {}).items()):
            try:
                declared = parse_world_datetime(value, label=key)
            except Exception as exc:
                raise AppPackageError(
                    f"{package.reference} instance {package.instance_id}: "
                    f"{key} is declared as the World clock origin but is not a "
                    f"timezone-aware instant: {value!r}"
                ) from exc
            if declared != origin:
                handoff_hint = (
                    " (this is the Agent handoff time; with an opening the "
                    "clock starts at opening.starts_at)"
                    if opening_starts_at
                    and declared == parse_world_datetime(world_epoch, label="world epoch")
                    else ""
                )
                raise AppPackageError(
                    f"{package.reference} instance {package.instance_id}: "
                    f"{key}={value} must equal the World clock origin "
                    f"{origin_text} ({'opening.starts_at' if opening_starts_at else 'world.epoch'})"
                    + handoff_hint
                )


def _compile_task_package(root: Path, value: dict[str, Any]) -> ResolvedTaskPackage:
    preflight = check_task(root, allow_development_smoke=True)
    if preflight["issues"]:
        raise AppPackageError(
            "Task source preflight failed: "
            + json.dumps(preflight["issues"], ensure_ascii=False)
        )
    _exact_fields(
        value,
        TASK_FIELDS,
        label="Task Package",
    )
    from .run_spec import validate_run_spec

    validate_run_spec(value)
    has_verifier = "verifier" in value
    has_development_smoke = "development_smoke_fixture" in value
    if has_verifier == has_development_smoke:
        raise AppPackageError(
            "Task Package must declare exactly one of verifier or "
            "development_smoke_fixture"
        )
    if value.get("projection") != "authoring":
        raise AppPackageError("Task Package projection must be authoring")
    from .identity import validate_task_identity

    try:
        task_identity = validate_task_identity(value)
    except ValueError as error:
        raise AppPackageError(str(error)) from error
    task_id = task_identity["task_id"]
    metadata = _task_metadata_projection(value.get("metadata"))
    instruction_path = _owned_path(root, str(value.get("instruction", "")))
    instruction = instruction_path.read_text(encoding="utf-8").strip()
    if not instruction:
        raise AppPackageError("Task Package instruction cannot be empty")
    try:
        validate_instruction(instruction)
    except (InstructionQualityError, ValueError) as exc:
        raise AppPackageError(f"Task Package instruction is invalid: {exc}") from exc

    environment, value, references = compile_environment_fields(root, value)
    desktop = environment["desktop"]
    instruction = delivery_instruction(
        instruction,
        environment["agent_runtime"],
        desktop["timezone"],
        locale=desktop["locale"],
    )
    if environment["agent_runtime"]["world_deadline_at"] is not None:
        # The delegating user knows the same deadline as the agent. NPCs do
        # not receive this task-wide information or any additional authority.
        environment["actors"]["principal"]["facts"]["task_delivery_deadline"] = (
            deadline_sentence(
                environment["agent_runtime"],
                desktop["timezone"],
                locale=desktop["locale"],
            )
        )
    if has_verifier:
        verifier = _resolve_verifier(
            root, value["verifier"], task_id=task_id, references=references
        )
        development_smoke_fixture = None
        if verifier == {"mode": "none"}:
            verifier_truth_refs = ()
            evaluation_lock = {"evaluation_mode": "none"}
        else:
            verifier_truth_refs = tuple(verifier["truth_refs"])
            evaluation_lock = {"verifier_runner_ref": verifier["runner_ref"]}
    else:
        verifier = None
        development_smoke_fixture = _resolve_development_smoke_fixture(
            value["development_smoke_fixture"]
        )
        verifier_truth_refs = ()
        evaluation_lock = {
            "development_smoke_fixture_ref": development_smoke_fixture["fixture_ref"]
        }

    environment["package_lock"].update(evaluation_lock)
    return ResolvedTaskPackage(
        **environment,
        **task_identity,
        metadata=dict(metadata),
        instruction=instruction,
        requirements=deepcopy(value.get("requirements", {})),
        verifier=verifier,
        development_smoke_fixture=development_smoke_fixture,
        verifier_truth_refs=verifier_truth_refs,
        verification_queries={
            row["id"]: row["record"]
            for row in verifier["evaluation"]["truths"]
            if "record" in row
        }
        if verifier and verifier != {"mode": "none"}
        else {},
        schema_id=TASK_PACKAGE_SCHEMA_ID,
    )


def compile_environment_fields(
    root: Path,
    value: dict[str, Any],
    *,
    overlay_field="task_overlay",
    filesystem_field="agent_filesystem",
    entries_field="task_entries",
):
    # The declared desktop timezone is the package-local interpretation for
    # authoring timestamps that intentionally omit an offset.
    desktop = value.get("desktop") or {}
    if not isinstance(desktop, dict):
        raise AppPackageError("desktop must be an object")
    _exact_fields(
        desktop,
        {"image", "locale", "timezone", "native_software"},
        label="Task desktop",
    )
    from ..native_software.manifest import resolve_packages

    try:
        native_software = resolve_packages(
            desktop.get("native_software", []), content_package_root()
        )
    except (OSError, ValueError) as exc:
        raise AppPackageError(f"invalid native software selection: {exc}") from exc
    # Installation recipes and artifact identities belong to the controller;
    # neither Engine nor the product desktop receives build administration.
    desktop = {key: value for key, value in desktop.items() if key != "native_software"}
    for field_name in ("image", "locale", "timezone"):
        if (
            not isinstance(desktop.get(field_name), str)
            or not desktop[field_name].strip()
        ):
            raise AppPackageError(f"desktop.{field_name} must be a non-empty string")
    try:
        resolve_timezone(desktop["timezone"])
    except ValueError as exc:
        raise AppPackageError(str(exc)) from exc

    world_declaration = value.get("world")
    if not isinstance(world_declaration, dict):
        raise AppPackageError("Task Package world must be an object")
    _exact_fields(world_declaration, {"ref", "epoch", "seed"}, label="Task world")
    world_package = resolve_content_package(
        world_declaration.get("ref"), expected_kind="world"
    )
    raw_epoch = world_declaration.get("epoch")
    if not isinstance(raw_epoch, str) or not raw_epoch.strip():
        raise AppPackageError("Task world.epoch must be an explicit timestamp")
    raw_seed = world_declaration.get("seed")
    if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
        raise AppPackageError("Task world.seed must be an explicit integer")
    try:
        normalized_epoch = parse_world_datetime(
            raw_epoch,
            label="world epoch",
        )
    except ValueError as exc:
        raise AppPackageError(str(exc)) from exc
    world = {"seed": raw_seed, "epoch": normalized_epoch.isoformat()}

    geography_declaration = value.get("geography")
    if not isinstance(geography_declaration, dict):
        raise AppPackageError("Task Package geography must be an object")
    _exact_fields(
        geography_declaration,
        {"ref", "content_digest"},
        label="Task geography",
    )
    geography_package = resolve_content_package(
        geography_declaration.get("ref"), expected_kind="geography"
    )
    if geography_package.content_digest != geography_declaration.get("content_digest"):
        raise AppPackageError(
            "Task geography content_digest does not match the selected package"
        )
    if geography_package.component("geography", required=True) is None:
        raise AppPackageError("Task geography package has no geography bundle")
    geography = geography_package.lock_dict()

    persona_declaration = value.get("persona")
    if not isinstance(persona_declaration, dict):
        raise AppPackageError("Task Package persona must be an object")
    persona_package = resolve_persona_selection(
        persona_declaration, label="Task persona"
    )
    persona_data = persona_package.component("persona", required=True)
    assert persona_data is not None
    persona = Persona.from_dict(persona_data)

    default_organizations = world_package.manifest.get("organization_dependencies", [])
    if not isinstance(default_organizations, list) or not all(
        isinstance(ref, str) for ref in default_organizations
    ):
        raise AppPackageError(
            "World organization_dependencies must contain pinned references"
        )
    selection = value.get("organization_selection", {})
    if not isinstance(selection, dict):
        raise AppPackageError("organization_selection must be an object")
    _exact_fields(selection, {"exclude_refs"}, label="organization_selection")
    excluded = set(
        _string_list(
            selection.get("exclude_refs"), label="organization_selection.exclude_refs"
        )
    )
    if excluded - set(default_organizations):
        raise AppPackageError(
            f"Cannot exclude undeclared organization dependencies: {sorted(excluded - set(default_organizations))}"
        )
    organization_rows = {
        "source:" + ref.split("@", 1)[0]: {"ref": ref}
        for ref in default_organizations
        if ref not in excluded
    }
    declared_organizations = value.get("organizations", [])
    if not isinstance(declared_organizations, list):
        raise AppPackageError("organizations must be a list")
    explicit_keys = set()
    for row in declared_organizations:
        if not isinstance(row, dict) or not isinstance(row.get("ref"), str):
            raise AppPackageError("Organization installation requires ref")
        identity = row["ref"].split("@", 1)[0]
        key = (
            "instance:" + str(row["instance_id"])
            if "instance_id" in row
            else "source:" + identity
        )
        if key in explicit_keys:
            raise AppPackageError("duplicate organization installation: " + key)
        explicit_keys.add(key)
        if "instance_id" in row:
            organization_rows.pop("source:" + identity, None)
        organization_rows[key] = row
    from ..composition.templates import expand_instances
    from ..composition.values import resolve

    from ..content.shared import collect_shared

    references, _shared = collect_shared(world_package.manifest["base_packs"])
    references.add("persona.current", "identity", persona.persona_id)
    organization_packages, references = expand_instances(
        list(organization_rows.values()), references=references
    )
    component_packages, references = expand_instances(
        value.get("components", []), references=references, kind="component"
    )
    # Task bindings and Actor declarations may reference exported instance values.
    # A service Actor's business_action payload is the one exception: its
    # {"$ref": "input.<field>"} names the model-supplied argument and is bound
    # per call by lifeworld/actors/business_actions.py, not by assembly. Hold
    # those payloads aside so one shared token can carry both dialects.
    value, deferred_payloads = _detach_business_action_payloads(value)
    value = resolve(value, references)
    _reattach_business_action_payloads(value, deferred_payloads)
    assembly = {
        "references": references.lock(),
        "instances": [
            {
                "id": package.instance_id,
                "ref": package.reference,
                "configuration": deepcopy(package.configuration),
                "templates": deepcopy(package.lineage),
            }
            for package in (*organization_packages, *component_packages)
            if getattr(package, "instance_id", "")
        ],
    }
    installed_organization_refs = {
        package.reference for package in organization_packages
    }
    for package in organization_packages:
        dependencies = package.manifest.get("organization_dependencies", [])
        missing = set(dependencies) - installed_organization_refs
        if missing:
            raise AppPackageError(
                f"{package.reference} requires organization packages: {sorted(missing)}"
            )
    organization_overlays = []
    for package in organization_packages:
        overlay = package.component("world_overlay", required=True)
        assert overlay is not None
        organization_overlays.append(
            _replace_persona_token(overlay, persona.persona_id)
        )

    raw_persona_overlay = persona_package.component("world_overlay")
    persona_overlay = (
        _replace_persona_token(raw_persona_overlay, persona.persona_id)
        if raw_persona_overlay is not None
        else None
    )
    raw_task_overlay = _optional_component(
        root, value.get(overlay_field), name=overlay_field
    )
    if raw_task_overlay is None:
        raise AppPackageError("Environment requires " + overlay_field)
    task_overlay = _replace_persona_token(raw_task_overlay, persona.persona_id)
    scope_overlays = [*organization_overlays, task_overlay]
    if persona_overlay is not None:
        scope_overlays.append(persona_overlay)
    (
        organization_ids,
        institution_ids,
        institution_operators,
    ) = _overlay_entity_ids(scope_overlays)
    (
        base_organization_ids,
        base_institution_ids,
        base_institution_operators,
        base_organization_kinds,
    ) = _base_entity_catalog(world_package.manifest["base_packs"])
    organization_ids.update(base_organization_ids)
    institution_ids.update(base_institution_ids)
    for institution_id, operators in base_institution_operators.items():
        institution_operators.setdefault(institution_id, set()).update(operators)
    organization_kinds = _organization_kinds(scope_overlays) | base_organization_kinds
    data_views: dict[str, dict[str, Any]] = {}
    organization_data_owners: dict[str, set[str]] = {}
    organization_processes: list[dict[str, Any]] = []
    for package, overlay in zip(
        organization_packages, organization_overlays, strict=True
    ):
        package_organization_ids, _, _ = _overlay_entity_ids(
            [
                {
                    "operations": [
                        row
                        for row in overlay.get("operations", [])
                        if row["operation"] == "add"
                    ]
                }
            ]
        )
        organization_data_owners[
            getattr(package, "instance_id", "") or package.package_id
        ] = package_organization_ids
        processes = package.component("processes")
        if processes is not None:
            process_owner = str(processes["organization_ref"])
            if process_owner not in package_organization_ids:
                raise AppPackageError(
                    f"{package.reference} processes reference unknown "
                    f"organization {process_owner!r}"
                )
            organization_processes.append(deepcopy(processes))
        from ..datasets.plan import normalize_views

        package_views = normalize_views(
            _replace_persona_token(
                package.manifest.get("data_views", {}), persona.persona_id
            )
        )
        for alias, view in package_views.items():
            owner = view["owner_ref"]
            if owner not in package_organization_ids:
                raise AppPackageError(
                    f"{package.reference} data view {alias} has an unknown organization owner: {owner}"
                )
            owner_views = data_views.setdefault("organization:" + owner, {})
            if alias in owner_views:
                raise AppPackageError(
                    f"Duplicate organization data view: {owner}/{alias}"
                )
            owner_views[alias] = view

    actors, actor_packages, instance_locks = _resolve_actors(
        declaration=value.get("actors"),
        persona_package=persona_package,
        persona_id=persona.persona_id,
        organization_packages=organization_packages,
    )
    apps, installed_app_refs = _resolve_apps(
        root=root,
        rows=value.get("apps"),
        persona=persona,
        organization_ids=organization_ids,
        organization_kinds=organization_kinds,
        institution_ids=institution_ids,
        institution_operators=institution_operators,
    )
    if not apps and not native_software:
        raise AppPackageError("Task must install an App or native CLI software")
    try:
        if apps:
            validate_current_product_discoverability(
                tuple(installation.package for installation in apps)
            )
    except (BusinessTruthError, ProductDiscoverabilityError) as exc:
        raise AppPackageError(f"Task App discoverability is invalid: {exc}") from exc
    required_app_refs = {
        str(ref)
        for package in organization_packages
        for ref in package.manifest.get("app_dependencies") or []
    }
    missing_apps = sorted(required_app_refs - installed_app_refs)
    if missing_apps:
        raise AppPackageError(
            f"missing Organization App Package dependencies: {missing_apps}"
        )

    from .persona_content import compose_persona_content

    persona_overlay = compose_persona_content(
        persona_overlay,
        actor_packages,
        _replace_persona_token,
        principal_id=persona.persona_id,
    )

    world_data = resolve_world_data_plan(
        {"base_packs": deepcopy(world_package.manifest["base_packs"])},
        persona_overlay=persona_overlay,
        organization_overlays=organization_overlays,
        task_overlay=task_overlay,
    )

    runtime_value = value.get("agent_runtime")
    agent_runtime = _validate_agent_runtime(runtime_value)
    if agent_runtime["world_deadline_at"] is not None:
        deadline = parse_world_datetime(agent_runtime["world_deadline_at"], label="world deadline")
        if deadline <= normalized_epoch:
            raise AppPackageError("world_deadline_at must be after the task world epoch")
    filesystem = value.get(filesystem_field)
    if type(filesystem) is not dict:
        raise AppPackageError("agent_filesystem must be an object")
    _exact_fields(
        filesystem,
        {entries_field, "base_pack", "base_pack_digest"},
        label="Task agent filesystem",
    )
    _required_fields(filesystem, {entries_field}, label="Environment filesystem")
    persona_filesystem = deepcopy(persona_package.manifest.get("filesystem") or {})
    if ("base_pack" in filesystem) != ("base_pack_digest" in filesystem):
        raise AppPackageError(
            "Task desktop selection requires both base_pack and base_pack_digest"
        )
    if "base_pack" in filesystem:
        persona_filesystem["base_pack_digest"] = filesystem["base_pack_digest"]
        persona_filesystem["base_pack"] = _strict_string(
            filesystem["base_pack"], label="agent_filesystem.base_pack"
        )
    if not persona_filesystem.get("base_pack"):
        raise AppPackageError(
            "Task agent_filesystem.base_pack is required when the selected Persona has no desktop attachment"
        )
    agent_filesystem = resolve_composed_agent_filesystem(
        persona_root=persona_package.root,
        persona_filesystem=persona_filesystem,
        task_root=root,
        task_entries=filesystem.get(entries_field),
    )
    python_plugins = []
    plugin_digests = {}
    plugin_roots = [
        (package.root, package, None)
        for package in (*organization_packages, *component_packages)
    ] + [
        (installation.package.package_root, None, installation) for installation in apps
    ]
    installed_plugins = {}
    from .content_packages import _directory_digest

    for package_root, organization_instance, selected_app in plugin_roots:
        descriptor = package_root / "worldengine.json"
        if not descriptor.is_file():
            continue
        from ..plugins.manifest import load_manifest

        manifest = load_manifest(package_root)
        if not manifest.entrypoint:
            continue
        content_digest = _directory_digest(package_root)
        runtime_root = package_root / (
            "python" if (package_root / "python.lock.json").is_file() else "src"
        )
        runtime_digest = (
            _directory_digest(runtime_root),
            json.dumps(manifest.value, sort_keys=True),
        )
        if (
            manifest.package_id in plugin_digests
            and plugin_digests[manifest.package_id] != runtime_digest
        ):
            raise AppPackageError(
                f"Python package installed with conflicting content: {manifest.package_id}"
            )
        plugin_digests[manifest.package_id] = runtime_digest
        instance_id = getattr(organization_instance, "instance_id", "") or (
            selected_app.package.app_id
            if selected_app and getattr(selected_app.package, "source_app_id", "")
            else manifest.package_id
        )
        configuration = getattr(organization_instance, "configuration", {})
        binding = deepcopy(
            configuration.get("binding", manifest.value.get("binding", {}))
        )
        component_owner = configuration.get("component_owner")
        if component_owner:
            from ..composition.components import validate_owner

            component_owner = validate_owner(component_owner)
            owner_kind, owner_ref = component_owner["kind"], component_owner["ref"]
            valid_owners = {
                "app": {item.package.app_id for item in apps},
                "organization": organization_ids,
                "person": {persona.persona_id}
                | {row["actor_id"] for row in actors["members"]},
            }
            if owner_ref not in valid_owners[owner_kind]:
                raise AppPackageError(
                    f"{instance_id}: unknown component owner {owner_kind}:{owner_ref}"
                )
            field = {
                "app": "app_id",
                "organization": "operator_ref",
                "person": "actor_id",
            }[owner_kind]
            if binding.get(field, owner_ref) != owner_ref:
                raise AppPackageError(
                    f"{instance_id}: component binding disagrees with its owner"
                )
            binding[field] = owner_ref
        if selected_app is not None and any(
            item["owner_app_id"] == selected_app.package.app_id
            and item["package_id"] == manifest.package_id
            for item in python_plugins
        ):
            continue
        if instance_id in installed_plugins:
            if (
                selected_app is not None
                and installed_plugins[instance_id] == manifest.package_id
            ):
                continue
            raise AppPackageError(
                "conflicting backend instance identity: " + instance_id
            )
        owning_app = selected_app or next(
            (
                item
                for item in apps
                if item.package.package_root.resolve() == package_root.resolve()
                and (
                    not binding.get("app_id")
                    or binding["app_id"] == item.package.app_id
                )
            ),
            None,
        )
        if component_owner and component_owner["kind"] == "app":
            owning_app = next(
                item for item in apps if item.package.app_id == component_owner["ref"]
            )
        if owning_app is None and manifest.app:
            # Portable bundles install identical code under separate component roots.
            # Names alone cannot establish ownership: both code and descriptor must match.
            for installation in apps:
                if (
                    getattr(organization_instance, "instance_id", "")
                    and binding.get("app_id")
                    and binding["app_id"] != installation.package.app_id
                ):
                    continue
                app_root = installation.package.package_root
                if not (app_root / "worldengine.json").is_file():
                    continue
                candidate = load_manifest(app_root)
                if (
                    candidate.package_id != manifest.package_id
                    or candidate.value != manifest.value
                ):
                    continue
                candidate_runtime = app_root / (
                    "python" if (app_root / "python.lock.json").is_file() else "src"
                )
                if _directory_digest(candidate_runtime) == runtime_digest[0]:
                    owning_app = installation
                    break
        if owning_app is not None and getattr(organization_instance, "instance_id", ""):
            owners = organization_data_owners.get(instance_id, set())
            app_scope = set(
                owning_app.binding.get("provider_scope", {}).get(
                    "organization_refs", []
                )
            )
            app_scope.update(filter(None, [owning_app.binding.get("operator_ref", "")]))
            if (
                owners and not owners <= app_scope
            ) or instance_id not in owning_app.binding.get("instance_refs", []):
                owning_app = None
        if owning_app is not None and owning_app.package.source_app_id:
            origin = owning_app.package.source_app_id
            if binding.get("app_id") == origin:
                binding["app_id"] = owning_app.package.app_id
            if origin in binding.get("app_interfaces", {}):
                binding["app_interfaces"][owning_app.package.app_id] = binding[
                    "app_interfaces"
                ].pop(origin)
        claimed_app = binding.get("app_id", "")
        if claimed_app and (
            owning_app is None or claimed_app != owning_app.package.app_id
        ):
            raise AppPackageError(
                f"{manifest.package_id}: binding.app_id must be its actual installed App; organization interfaces use explicit app_interfaces"
            )
        owner_key = (
            (
                getattr(organization_instance, "instance_id", "")
                or organization_instance.package_id
            )
            if organization_instance is not None
            else instance_id
        )
        owned_organizations = set(organization_data_owners.get(owner_key, ()))
        if component_owner and component_owner["kind"] == "organization":
            owned_organizations.add(component_owner["ref"])
        if organization_instance is None:
            for organization in organization_packages:
                if organization.root.resolve() == package_root.resolve():
                    owned_organizations.update(
                        organization_data_owners.get(
                            getattr(organization, "instance_id", "")
                            or organization.package_id,
                            (),
                        )
                    )
        if owning_app is not None:
            owned_organizations.update(
                filter(None, [owning_app.binding.get("operator_ref", "")])
            )
            owned_organizations.update(
                owning_app.binding.get("provider_scope", {}).get(
                    "organization_refs", []
                )
            )
        for field_name in (
            "operator_ref",
            "organization_ref",
            "organization_id",
            "actor_delegation",
        ):
            ref = binding.get(field_name)
            if ref and ref not in owned_organizations:
                raise AppPackageError(
                    f"{manifest.package_id}: {field_name} is outside the package's owned or installed organization scope: {ref}"
                )
        if binding.get("actor_id"):
            allowed_actors = set(owned_organizations)
            allowed_actors.update(
                row["actor_id"]
                for row in actors["members"]
                if row["attributes"].get("organization_ref") in owned_organizations
            )
            if owning_app is not None:
                allowed_actors.add(persona.persona_id)
            if component_owner and component_owner["kind"] == "person":
                allowed_actors.add(component_owner["ref"])
            if binding["actor_id"] not in allowed_actors:
                raise AppPackageError(
                    f"{manifest.package_id}: background actor is not owned by the package"
                )
        from .initial_facts import provider_facts

        initial_facts = provider_facts(
            configuration.get("initial_facts", {}),
            package_id=manifest.package_id,
            content_digest=content_digest,
            instance_id=instance_id,
            owner=component_owner,
        )
        python_plugins.append(
            {
                "owner_app_id": owning_app.package.app_id if owning_app else "",
                "component_owner": deepcopy(component_owner),
                "initialization_contracts": deepcopy(
                    manifest.value.get("initialization_contracts", {})
                ),
                "initial_facts": initial_facts,
                "package_id": manifest.package_id,
                "instance_id": instance_id,
                "version": manifest.version,
                "entrypoint": manifest.entrypoint,
                "content_digest": content_digest,
                "source_root": str(package_root),
                "binding": binding,
                "data_views": deepcopy(
                    configuration.get(
                        "data_views", manifest.value.get("data_views", {})
                    )
                ),
                "scope_owners": sorted(owned_organizations),
                "record_schemas": deepcopy(manifest.value.get("record_schemas", {})),
                "event_schemas": deepcopy(manifest.value.get("event_schemas", {})),
                "service_exports": deepcopy(manifest.value.get("service_exports", {})),
                "service_requirements": deepcopy(
                    manifest.value.get("service_requirements", {})
                ),
                "initialize_after": deepcopy(
                    manifest.value.get("initialize_after", [])
                ),
            }
        )
        installed_plugins[instance_id] = manifest.package_id

    for plugin_row in python_plugins:
        if plugin_row["instance_id"] == "mailhub":
            grants = list(plugin_row["binding"].get("actor_grants", []))
            for member in actors["members"]:
                if member["attributes"].get("organization_role_id") == "mailhub-contact":
                    grants.append(
                        {
                            "actor_id": member["actor_id"],
                            "policy_id": "actor.llm-service",
                            "commands": ["mailhub.deliver_npc_reply"],
                            "views": ["mailhub.read_npc_correspondence"],
                        }
                    )
            if grants:
                plugin_row["binding"] = {**plugin_row["binding"], "actor_grants": grants}

    from .actor_interfaces import actor_interface_report

    actor_interface_report(actors, python_plugins)

    from .initial_facts import bind_initial_facts

    bind_initial_facts(
        value.get("initial_facts", []),
        [persona_package, *actor_packages],
        python_plugins,
        organizations=organization_packages,
        ownership=organization_data_owners,
    )
    known_instances = {item["instance_id"] for item in python_plugins}
    for installation in apps:
        missing = set(installation.binding.get("instance_refs", [])) - known_instances
        if missing:
            raise AppPackageError(
                f"{installation.package.app_id}: unknown backend instances {sorted(missing)}"
            )

    from ..plugins.service_contracts import validate_service_graph

    try:
        service_order = validate_service_graph(
            apps, python_plugins, actor_id=persona.persona_id
        )
        python_plugins.sort(key=lambda row: service_order.index(row["instance_id"]))
    except ValueError as exc:
        raise AppPackageError(str(exc)) from exc

    from ..datasets.plan import load_task_overlay, normalize_views, resolve_data_plan

    app_data_owners: dict[str, set[str]] = {}
    for installation in apps:
        package_root = installation.package.package_root
        descriptor = package_root / "worldengine.json"
        raw_views = (
            json.loads(descriptor.read_text()).get("data_views", {})
            if descriptor.is_file()
            else {}
        )
        raw_views = {**installation.package.data_views, **raw_views}
        own_views = normalize_views(
            _replace_persona_token(raw_views, persona.persona_id)
        )
        binding = installation.binding
        allowed_owners = {
            "app:" + installation.package.app_id,
            str(binding.get("operator_ref", "")),
        }
        allowed_owners.update(
            binding.get("provider_scope", {}).get("organization_refs", [])
        )
        allowed_owners.discard("")
        app_data_owners[installation.package.app_id] = allowed_owners
        for alias, view in own_views.items():
            if view["owner_ref"] not in allowed_owners:
                raise AppPackageError(
                    f"App {installation.package.app_id} data view {alias} is outside its organization binding"
                )
        data_views["app:" + installation.package.app_id] = own_views
    for plugin in python_plugins:
        manifest = load_manifest(plugin["source_root"])
        inherited = {}
        allowed_owners = {"package:" + plugin["instance_id"]}
        if plugin["component_owner"] and plugin["component_owner"]["kind"] == "person":
            allowed_owners.add("person:" + plugin["component_owner"]["ref"])
        if manifest.organization:
            organization = json.loads(
                (manifest.root / manifest.organization).read_text()
            )
            inherited.update(organization.get("data_views", {}))
            allowed_owners.update(
                organization_data_owners.get(organization["package_id"], set())
            )
        if plugin["owner_app_id"]:
            # A bundle's app.json may be generated in a separate component root.
            # Only the actual installed owner can contribute App data authority.
            component = next(
                item.package
                for item in apps
                if item.package.app_id == plugin["owner_app_id"]
            )
            inherited.update(component.data_views)
            allowed_owners.update(app_data_owners.get(component.app_id, set()))
        inherited.update(manifest.value.get("data_views", {}))
        if plugin["instance_id"] != manifest.package_id:
            inherited = deepcopy(plugin["data_views"])
        allowed_owners.update(plugin["scope_owners"])
        package_views = normalize_views(
            _replace_persona_token(inherited, persona.persona_id)
        )
        for alias, view in package_views.items():
            if view["owner_ref"] not in allowed_owners:
                raise AppPackageError(
                    f"Python package {manifest.package_id} data view {alias} is outside its installed organization/App binding"
                )
        owner_key = "package:" + plugin["instance_id"]
        selected_owner = plugin["binding"].get("dataset_owner", owner_key)
        allowed_bindings = {owner_key} | {
            owner
            if owner.startswith(("app:", "package:", "person:"))
            else "organization:" + owner
            for owner in allowed_owners
        }
        if selected_owner not in allowed_bindings:
            raise AppPackageError(
                f"Python package {manifest.package_id} dataset_owner is outside its installed binding"
            )
        data_views[owner_key] = package_views
    data_plan = resolve_data_plan(
        world_package.manifest.get("datasets", []),
        data_views,
        load_task_overlay(root, value.get("data_overlay"), persona.persona_id),
        source_root=content_package_root(),
    )

    from ..opening.plan import compile_opening

    opening = compile_opening(
        root,
        value.get("opening"),
        seed=raw_seed,
        handoff_at=world["epoch"],
        references=references.lock(),
    )
    check_clock_origins(
        (*organization_packages, *component_packages),
        opening_starts_at=(value.get("opening") or {}).get("starts_at"),
        world_epoch=world["epoch"],
    )
    package_lock = {
        "schema_id": "lifeworld.package-composition-lock",
        "engine_version": ENGINE_VERSION,
        "world": world_package.lock_dict(),
        "geography": geography_package.lock_dict(),
        "persona": persona_package.lock_dict(),
        "organizations": [package.lock_dict() for package in organization_packages],
        "components": [package.lock_dict() for package in component_packages],
        "personas": [package.lock_dict() for package in actor_packages],
        "actor_instances": instance_locks,
        "initial_facts": {
            row["instance_id"]: deepcopy(row["initial_facts"]) for row in python_plugins
        },
        "app_refs": sorted(installed_app_refs),
    }
    from ..world_data.packs import _pack_root

    return (
        {
            "root": root,
            "base_data_root": _pack_root(),
            "assembly": assembly,
            "opening": opening,
            "persona": persona,
            "persona_data": dict(persona_data),
            "world": world,
            "geography": geography,
            "geography_packages": (geography_package,),
            "world_data": world_data,
            "agent_runtime": agent_runtime,
            "agent_filesystem": agent_filesystem,
            "desktop": dict(desktop),
            "native_software": tuple(native_software),
            "apps": apps,
            "actors": actors,
            "data_plan": data_plan,
            "organization_processes": tuple(organization_processes),
            "package_lock": package_lock,
            "python_plugins": tuple(python_plugins),
        },
        value,
        references,
    )


def compile_task_package(task_root: str | Path) -> ResolvedTaskPackage:
    root = Path(task_root).resolve()
    value = _load_object(root / "task.json")
    schema_id = value.get("schema_id")
    if schema_id != TASK_PACKAGE_SCHEMA_ID:
        raise AppPackageError(
            f"unsupported Task Package schema identity: {schema_id!r}; "
            f"expected {TASK_PACKAGE_SCHEMA_ID!r}"
        )
    return _compile_task_package(root, value)


def load_engine_bundle(bundle_root: str | Path) -> ResolvedTaskPackage:
    """Load a portable, compiler-produced Engine Bundle inside an Engine Pod."""
    root = Path(bundle_root).resolve()
    value = _load_object(root / "task.json")
    schema_id = str(value.get("schema_id", ""))
    if schema_id != TASK_PACKAGE_SCHEMA_ID:
        raise AppPackageError("unsupported Engine Bundle schema identity")
    if value.get("projection") != "engine":
        raise AppPackageError("Engine Bundle projection must be engine")
    from .identity import validate_task_identity

    try:
        task_identity = validate_task_identity(value)
    except ValueError as error:
        raise AppPackageError(str(error)) from error
    environment = load_environment_fields(root, value)
    raw_truth_refs = value.get("verifier_truth_refs")
    if type(raw_truth_refs) is not list or any(
        type(row) is not str for row in raw_truth_refs
    ):
        raise AppPackageError("Engine Bundle verifier_truth_refs is invalid")
    catalog = current_verifier_truth_catalog()
    selected = tuple(raw_truth_refs)
    for truth_ref in selected:
        catalog.require_truth(truth_ref)
    canonical = tuple(
        row.truth_ref for row in catalog.truths if row.truth_ref in set(selected)
    )
    if selected != canonical:
        raise AppPackageError(
            "Engine Bundle verifier_truth_refs is not a canonical subset"
        )
    from ..verifier.record_contract import validate_selector

    requirements = value["requirements"]
    if requirements:
        from .requirements import validate as validate_requirements

        validate_requirements(requirements)
    verification_queries = value.get("verification_queries")
    if type(verification_queries) is not dict:
        raise AppPackageError("Engine Bundle requires verification_queries")
    verification_queries = {
        key: validate_selector(query) for key, query in verification_queries.items()
    }

    return ResolvedTaskPackage(
        **environment,
        **task_identity,
        metadata=_task_metadata_projection(value.get("metadata")),
        instruction="",
        verifier=None,
        development_smoke_fixture=None,
        verifier_truth_refs=selected,
        verification_queries=verification_queries,
        requirements=deepcopy(requirements),
        schema_id=schema_id,
    )


def load_environment_fields(root: Path, value: dict[str, Any]):
    persona_data = value.get("persona")
    app_rows = value.get("apps")
    if not isinstance(persona_data, dict) or not isinstance(app_rows, list):
        raise AppPackageError("invalid Engine Bundle projection")
    persona = Persona.from_dict(persona_data)
    installations: list[ResolvedAppInstallation] = []
    for row in app_rows:
        if not isinstance(row, dict):
            raise AppPackageError("invalid Engine Bundle App entry")
        app_id = str(row.get("app_id", ""))
        runtime = row.get("runtime") or {}
        if not isinstance(runtime, dict):
            raise AppPackageError("invalid Engine Bundle runtime")
        package = load_app_package(root / "apps" / app_id)
        if row.get("source_app_id") != package.app_id:
            raise AppPackageError("Engine Bundle App source identity mismatch")
        if app_id != package.app_id:
            from ..composition.apps import install_identity

            package = install_identity(
                package,
                {
                    "id": app_id,
                    "domain": row["domain"],
                    "display_name": row["display_name"],
                },
            )
        try:
            interfaces = tuple(
                validate_app_interfaces(
                    row.get("interfaces"), label=f"{app_id}.interfaces"
                )
            )
        except RuntimeCapabilityContractError as exc:
            raise AppPackageError(str(exc)) from exc
        if not set(interfaces).issubset(package.supported_interfaces):
            raise AppPackageError(
                f"Engine Bundle {app_id}: selected interface is not implemented"
            )
        if package.content_digest != row.get("content_digest"):
            raise AppPackageError(f"Engine Bundle digest mismatch: {app_id}")
        permissions = permission_profile_from_engine_bundle(
            app_id, row.get("permissions")
        )
        validate_permission_subset(permissions, package.requested_permissions)
        initial_state = row.get("initial_state") or {}
        if not isinstance(initial_state, dict):
            raise AppPackageError("Engine Bundle initial_state must be an object")
        binding = row.get("binding") or {}
        if not isinstance(binding, dict):
            raise AppPackageError("Engine Bundle App binding must be an object")
        _exact_fields(
            binding,
            {
                "mode",
                "operator_ref",
                "institution_refs",
                "provider_scope",
                "configuration",
                "instance_refs",
                "service_bindings",
            },
            label=f"{app_id}.binding",
        )
        if binding.get("mode") != package.operating_model:
            raise AppPackageError(f"{app_id}.binding.mode is not canonical")
        _string_list(
            binding.get("instance_refs"), label=f"{app_id}.binding.instance_refs"
        )
        operator_ref = str(binding.get("operator_ref", "")).strip()
        institution_refs = _string_list(
            binding.get("institution_refs"), label=f"{app_id}.binding.institution_refs"
        )
        provider_scope = binding.get("provider_scope")
        if not isinstance(provider_scope, dict) or set(provider_scope) != {
            "organization_refs",
            "organization_kinds",
            "institution_refs",
        }:
            raise AppPackageError(f"{app_id}.binding.provider_scope is not canonical")
        for field_name in provider_scope:
            _string_list(
                provider_scope[field_name],
                label=f"{app_id}.binding.provider_scope.{field_name}",
            )
        if package.operating_model == "local_personal" and (
            operator_ref or institution_refs or any(provider_scope.values())
        ):
            raise AppPackageError(
                f"{app_id} local_personal App has a non-empty tenant binding"
            )
        if package.operating_model == "provider_portal" and not operator_ref:
            raise AppPackageError(
                f"{app_id} provider_portal requires binding.operator_ref"
            )
        from ..apps.client_delivery import select_client

        selected = row.get("gui_client")
        if not isinstance(selected, dict):
            raise AppPackageError("Engine Bundle requires gui_client selection")
        choice = (
            {
                "variant": selected["variant"],
                "artifact_digest": selected["artifact_digest"],
            }
            if selected.get("kind") not in {None, "website"}
            else None
        )
        gui_client = select_client(package, interfaces, choice)
        if selected != gui_client:
            raise AppPackageError("Engine Bundle GUI client mismatch")
        if gui_client.get("kind") in {"native", "web_desktop"}:
            from ..apps.client_delivery import artifact_digest, owned_file

            artifact = owned_file(root, f"client-artifacts/{app_id}/client.zip")
            if artifact_digest(artifact.read_bytes()) != gui_client["artifact_digest"]:
                raise AppPackageError("Engine Bundle client artifact digest mismatch")
        installations.append(
            ResolvedAppInstallation(
                package,
                permissions,
                dict(initial_state),
                interfaces,
                dict(binding),
                gui_client,
                _signed_in(row, label=app_id),
            )
        )
    expected_interfaces = {
        row.package.app_id: list(row.interfaces) for row in installations
    }
    if value.get("app_interfaces") != expected_interfaces or len(
        expected_interfaces
    ) != len(installations):
        raise AppPackageError("Engine Bundle app_interfaces mismatch")
    from ..composition.values import References
    from ..opening.plan import validate_program

    assembly = value.get("assembly", {})
    if (
        type(assembly) is not dict
        or set(assembly) != {"references", "instances"}
        or not isinstance(assembly["instances"], list)
    ):
        raise AppPackageError("Engine Bundle requires its current assembly graph")
    References.from_lock(assembly["references"])
    opening = (
        validate_program(value["opening"]) if value.get("opening") is not None else None
    )
    world = value.get("world") or {}
    if not isinstance(world, dict):
        raise AppPackageError("Engine Bundle world must be an object")
    geography_lock = value.get("geography")
    if not isinstance(geography_lock, dict):
        raise AppPackageError("Engine Bundle geography lock is required")
    _exact_fields(
        geography_lock,
        {"kind", "ref", "package_id", "version", "content_digest"},
        label="Engine Bundle geography lock",
    )
    if geography_lock.get("kind") != "geography":
        raise AppPackageError("Engine Bundle geography kind must be geography")
    geography_root = _owned_path(
        root,
        "geography/"
        + str(geography_lock.get("package_id", ""))
        + "/"
        + str(geography_lock.get("version", "")),
        file=False,
    )
    from .content_packages import load_content_package_directory

    geography_package = load_content_package_directory(
        geography_root, reference=str(geography_lock.get("ref", ""))
    )
    if (
        geography_package.kind != "geography"
        or geography_package.content_digest != geography_lock.get("content_digest")
    ):
        raise AppPackageError("Engine Bundle geography package digest mismatch")
    from ..world_data.packs import world_data_source

    with world_data_source(root / "world-data"):
        world_data = validate_resolved_world_data_plan(value.get("world_data"))
    if "actors" not in value:
        raise AppPackageError("Engine Bundle actors declaration is required")
    actors = _validate_actor_declaration(value["actors"])
    package_lock = value.get("packages") or {}
    from ..datasets.plan import validate_data_plan

    data_plan = validate_data_plan(value.get("data_plan"))
    organization_process_rows = value.get("organization_processes") or []
    if not isinstance(organization_process_rows, list):
        raise AppPackageError("Engine Bundle organization_processes is invalid")
    organization_processes = tuple(
        validate_organization_processes(
            row, reference="Engine Bundle Organization processes"
        )
        for row in organization_process_rows
    )
    if not isinstance(package_lock, dict):
        raise AppPackageError("Engine Bundle packages must be an object")
    if package_lock.get("geography") != geography_lock:
        raise AppPackageError("Engine Bundle geography disagrees with its package lock")
    desktop = value.get("desktop")
    if not isinstance(desktop, dict):
        raise AppPackageError("Engine Bundle desktop must be an object")
    _exact_fields(
        desktop, {"image", "locale", "timezone"}, label="Engine Bundle desktop"
    )
    for field_name in ("image", "locale", "timezone"):
        if (
            not isinstance(desktop.get(field_name), str)
            or not desktop[field_name].strip()
        ):
            raise AppPackageError(
                f"Engine Bundle desktop.{field_name} must be a non-empty string"
            )
    try:
        resolve_timezone(desktop["timezone"])
    except ValueError as exc:
        raise AppPackageError(str(exc)) from exc
    plugin_rows = value.get("python_plugins", [])
    if not isinstance(plugin_rows, list):
        raise AppPackageError("Engine Bundle python_plugins must be a list")
    initial_lock = value["packages"].get("initial_facts")
    if type(initial_lock) is not dict or set(initial_lock) != {
        row.get("instance_id") for row in plugin_rows if isinstance(row, dict)
    }:
        raise AppPackageError(
            "Engine Bundle requires initial fact locks for every provider"
        )
    from .content_packages import _directory_digest

    for descriptor in plugin_rows:
        if (
            type(descriptor) is not dict
            or set(descriptor)
            != {
                "owner_app_id",
                "component_owner",
                "initialization_contracts",
                "initial_facts",
                "package_id",
                "instance_id",
                "version",
                "entrypoint",
                "content_digest",
                "binding",
                "data_views",
                "scope_owners",
                "record_schemas",
                "event_schemas",
                "service_exports",
                "service_requirements",
                "initialize_after",
            }
            or not isinstance(descriptor.get("package_id"), str)
        ):
            raise AppPackageError("Engine Bundle Python plugin descriptor is invalid")
        owner_app_id = descriptor.get("owner_app_id")
        if type(owner_app_id) is not str or (
            owner_app_id
            and owner_app_id not in {item.package.app_id for item in installations}
        ):
            raise AppPackageError("Engine Bundle plugin requires a valid owner_app_id")
        plugin_root = _owned_path(
            root, "plugins/" + descriptor["package_id"], file=False
        )
        if _directory_digest(plugin_root) != descriptor.get("content_digest"):
            raise AppPackageError(
                f"Engine Bundle Python plugin digest mismatch: {descriptor['package_id']}"
            )
        from ..plugins.manifest import load_manifest

        manifest = load_manifest(plugin_root)
        if manifest.kind == "component":
            from ..composition.components import validate_owner

            owner = validate_owner(descriptor.get("component_owner"))
            instance = next(
                (
                    row
                    for row in value["assembly"]["instances"]
                    if row["id"] == descriptor["instance_id"]
                ),
                None,
            )
            owner_field = {
                "person": "actor_id",
                "app": "app_id",
                "organization": "operator_ref",
            }[owner["kind"]]
            if (
                instance is None
                or instance["configuration"].get("component_owner") != owner
                or descriptor["binding"].get(owner_field) != owner["ref"]
            ):
                raise AppPackageError(
                    "Engine Bundle component owner disagrees with its locked installation"
                )
        for contract_field, empty in (
            ("service_exports", {}),
            ("service_requirements", {}),
            ("initialize_after", []),
            ("initialization_contracts", {}),
        ):
            if descriptor.get(contract_field) != manifest.value.get(
                contract_field, empty
            ):
                raise AppPackageError(
                    f"Engine Bundle {contract_field} disagree with the selected source"
                )
        from ..plugins.initialization import validate_initial_facts

        facts = descriptor.get("initial_facts")
        if facts != initial_lock[descriptor["instance_id"]]:
            raise AppPackageError(
                "Engine Bundle initial facts disagree with its composition lock"
            )
        validate_initial_facts(descriptor["initialization_contracts"], facts)

    from ..plugins.service_contracts import validate_service_graph

    try:
        validate_service_graph(installations, plugin_rows, actor_id=persona.persona_id)
    except ValueError as exc:
        raise AppPackageError(str(exc)) from exc

    return {
        "root": root,
        "base_data_root": root / "world-data",
        "assembly": deepcopy(assembly),
        "opening": opening,
        "persona": persona,
        "persona_data": dict(persona_data),
        "world": dict(world),
        "geography": dict(geography_lock),
        "geography_packages": (geography_package,),
        "world_data": world_data,
        "agent_runtime": None,
        "agent_filesystem": AgentFilesystemPlan.empty(),
        "desktop": dict(desktop),
        "apps": tuple(installations),
        "actors": dict(actors),
        "data_plan": deepcopy(data_plan),
        "organization_processes": organization_processes,
        "package_lock": dict(package_lock),
        "python_plugins": tuple(
            {**item, "source_root": str(root / "plugins" / item["package_id"])}
            for item in value.get("python_plugins", [])
        ),
    }


def load_task_runtime(task_root: str | Path) -> ResolvedTaskPackage:
    """Load a Task Package from its explicit projection discriminator."""
    root = Path(task_root).resolve()
    value = _load_object(root / "task.json")
    projection = value.get("projection")
    if projection == "engine":
        return load_engine_bundle(root)
    if projection == "authoring":
        return compile_task_package(root)
    raise AppPackageError(f"unsupported Task Package projection: {projection!r}")
