"""Transactional host for declarative macro/meso/micro background processes."""

from __future__ import annotations
import hashlib
from copy import deepcopy
from dataclasses import replace
from typing import Any
from ..core.base_system import BaseSystem
from ..core.event_contracts import CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents, WorldEvents
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected
from .processes import (
    ProcessContext,
    ProcessDefinitionError,
    ProcessSpec,
    evaluator_for,
    external_observation_payload,
)
from .regional_impacts import (
    REGIONAL_DRIVER_COMPONENTS,
    RegionalImpactLayers,
    RegionalImpactProfile,
    derive_regional_drivers_for_layers,
    dispatch_regional_drivers_if_enabled,
    regional_driver_component,
    register_regional_impact_source,
)
from .scientific_processes import initial_state_for, validate_scientific_spec

# Register the road-network evaluator before validating declared background processes.
from .traffic_process import traffic_assignment as _traffic_assignment  # noqa: F401

_FORBIDDEN_KEYS = {
    "agent_action",
    "agent_tool",
    "when_agent",
    "after_agent",
    "verifier",
    "verifier_state",
    "expected_result",
    "desired_outcome",
    "force_outcome",
    "task_success",
    "just_before_agent_checkout",
}


def _reject_agent_conditioning(value: Any, path: str = "world_dynamics") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ProcessDefinitionError(
                    f"{path}: dynamics field names must be strings"
                )
            normalized = key.strip().lower()
            if normalized in _FORBIDDEN_KEYS:
                raise ProcessDefinitionError(
                    f"{path}.{key}: dynamics cannot condition on agent or verifier state"
                )
            _reject_agent_conditioning(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_agent_conditioning(item, f"{path}[{index}]")


_KIND_PRIORITY = {
    "external_observation": 0,
    "risk_hazard": 0,
    "policy_transition": 5,
    "macro_signal": 10,
    "coupled_macro": 10,
    "supply_arrival": 20,
    "resource_flow": 20,
    "aggregate_demand": 30,
    "market_pricing": 40,
    "market_network": 40,
    "traffic_flow": 40,
    "traffic_assignment": 40,
    "institution_workload": 40,
    "information_publication": 60,
    "network_diffusion": 70,
}


class BackgroundProcessHost(BaseSystem):
    """Own process manifests, clocks, macro state, and auditable sample receipts."""

    name = "simulation"
    schema_id = "lifeworld.world-dynamics"
    _MAX_PROCESSES_PER_MOMENT = 10000

    def __init__(self, ctx):
        super().__init__(ctx)
        self.specs: dict[str, ProcessSpec] = {}
        self.runtime: dict[str, dict[str, Any]] = {}
        self.macro: dict[str, dict[str, Any]] = {}
        self.samples: list[dict[str, Any]] = []
        self.profiles: dict[str, Any] = {}
        self.regional_impact_layers = RegionalImpactLayers(False, False)
        self.regional_impact_profiles: dict[str, RegionalImpactProfile] = {}
        self.external_driver_plan_digests: list[str] = []
        self.regional_owners = {}
        self.regional_receipts = {}
        self.regional_area_bindings = {}

    def register_regional_owner(self, owner):
        ref = owner.owner_ref
        if ref in self.regional_owners:
            raise ProcessDefinitionError(f"duplicate regional resource owner: {ref}")
        self.regional_owners[ref] = owner

    def regional_areas_for_place(self, place_id):
        place = self.ctx.get_system("spatial").place(place_id) or {}
        attrs = place.get("attributes", {})
        matches = {place_id, f"area:{place_id}"}
        if attrs.get("regional_area_ref"):
            matches.add(attrs["regional_area_ref"])
        for area, selector in self.regional_area_bindings.items():
            fields = {
                "place_ids": place_id,
                "cities": place.get("city"),
                "districts": attrs.get("district"),
                "kinds": place.get("kind"),
                "geography_bundle_refs": attrs.get("geography_bundle_ref"),
            }
            if all((fields[key] in values for key, values in selector.items())):
                matches.add(area)
        return tuple(sorted(matches))

    @property
    def external_driver_plans(self):
        """Kernel-owned compiled plans used by both scheduling and the ledger."""
        return self.ctx.kernel.external_driver_plans

    def register(self) -> None:
        register_regional_impact_source(self.ctx.kernel.derived_causal_sources)
        self.ctx.bus.subscribe(
            WorldEvents.HAZARD_OBSERVATION_RECORDED,
            self._on_hazard_observation,
            subscriber_name="regional-impact",
            priority=-1000,
        )
        for event_type in (
            SystemEvents.REGIONAL_LOGISTICS_THROUGHPUT_CHANGED,
            SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
            SystemEvents.REGIONAL_WORKFORCE_ATTENDANCE_PRESSURE_CHANGED,
        ):
            self.ctx.bus.subscribe(
                event_type,
                self._on_regional_driver_changed,
                subscriber_name=self.name,
                priority=4,
            )
        self.ctx.bus.subscribe(
            "SimulationProcessCommitted",
            self._on_process_committed,
            subscriber_name=self.name,
            priority=4,
        )
        self.ctx.bus.subscribe(
            "MacroSignalUpdated",
            self._on_macro_updated,
            subscriber_name=self.name,
            priority=4,
        )
        self.ctx.bus.subscribe(
            WorldEvents.COST_INDEX_CHANGED,
            self._on_cost_index_changed,
            subscriber_name=self.name,
            priority=4,
        )
        self.ctx.bus.subscribe(
            WorldEvents.LABOR_AVAILABILITY_CHANGED,
            self._on_labor_availability_changed,
            subscriber_name=self.name,
            priority=4,
        )
        registry = self.ctx.kernel.registry
        registry.register_command(
            "simulation.process.commit", self._plan_process_commit
        )
        registry.register_command("simulation.macro.set", self._plan_macro_set)
        registry.register_query(
            "simulation.regional_driver.read", self._query_regional_driver
        )
        registry.register_query("simulation.signal.read", self._query_signal)
        registry.register_invariant("simulation_process_state", self._check_invariants)

    def _query_signal(self, payload, actor_ref, resource_ref, constraints):
        """One published index, never the process state or its future schedule.

        Package grants select signals; the package owns how (or whether) the
        observation influences its business. Missing signals have no neutral default.
        """
        factor = payload.get("factor")
        if not isinstance(factor, str) or not factor or factor.startswith("regional:"):
            raise CommandRejected(
                "invalid_signal", "a named background index is required"
            )
        row = self.macro.get(factor)
        if row is None:
            return {"factor": factor, "published": False}
        return {
            "factor": factor,
            "published": True,
            "value": row["value"],
            "unit": "index",
            "updated_at_sec": row["updated_at_sec"],
        }

    def _query_regional_driver(self, payload, actor_ref, resource_ref, constraints):
        """Read one published regional driver for one area.

        Consumers get a single named component and nothing else: this is the
        narrow read that lets an organization decide whether it can operate,
        without handing it the whole macro table or any process internals.
        A driver that has not been published yet is reported as absent rather
        than defaulted, so callers must decide explicitly what that means.
        """
        del actor_ref, resource_ref, constraints
        area = str(payload.get("area", "")).strip()
        component = str(payload.get("component", "")).strip()
        if not area or not component:
            raise CommandRejected(
                "invalid_regional_driver_query", "area and component are required"
            )
        if component not in REGIONAL_DRIVER_COMPONENTS:
            raise CommandRejected(
                "unknown_regional_driver_component",
                f"unsupported regional driver component: {component}",
            )
        row = self.macro.get(f"regional:{area.removeprefix('area:')}:{component}")
        if row is None:
            return {"area": area, "component": component, "published": False}
        return {
            "area": area,
            "component": component,
            "published": True,
            "value": float(row["value"]),
            "updated_at_sec": int(row["updated_at_sec"]),
        }

    def configure(self, declaration: dict[str, Any] | None) -> None:
        declaration = deepcopy(declaration or {})
        if not declaration:
            return
        if not isinstance(declaration, dict):
            raise ProcessDefinitionError("world_dynamics must be an object")
        _reject_agent_conditioning(declaration)
        allowed_fields = {
            "schema_id",
            "profiles",
            "calibration_profile",
            "macro_drivers",
            "background_processes",
        }
        unknown_fields = sorted(set(declaration) - allowed_fields)
        if unknown_fields:
            raise ProcessDefinitionError(
                "world_dynamics contains unknown fields: " + ", ".join(unknown_fields)
            )
        version = str(declaration.get("schema_id", ""))
        if version != self.schema_id:
            raise ProcessDefinitionError(
                f"world_dynamics.schema_id must be {self.schema_id}"
            )
        self.profiles = deepcopy(declaration.get("profiles") or {})
        self._configure_regional_impacts()
        rows = []
        for row in declaration.get("macro_drivers") or []:
            item = dict(row)
            item.setdefault("kind", "macro_signal")
            rows.append(item)
        rows.extend(deepcopy(declaration.get("background_processes") or []))
        candidates = []
        targets = {}
        from .contracts import write_targets

        for installed in self.specs.values():
            if installed.enabled:
                for target in write_targets(installed, self.ctx):
                    targets[target] = installed.process_id
        identifiers = set(self.specs)
        for row in rows:
            if not isinstance(row, dict):
                raise ProcessDefinitionError("background process must be an object")
            if row.get("start_after_sec") is not None:
                if row.get("start_sec") is not None:
                    raise ProcessDefinitionError(
                        "process cannot declare both start_sec and start_after_sec"
                    )
                offset = row.pop("start_after_sec")
                if type(offset) is not int or offset < 0:
                    raise ProcessDefinitionError(
                        "start_after_sec must be a nonnegative integer"
                    )
                row["start_sec"] = self.ctx.clock.seconds() + offset
            spec = ProcessSpec.from_dict(row)
            self._validate_spec(spec)
            if spec.process_id in identifiers:
                raise ProcessDefinitionError(f"duplicate process_id: {spec.process_id}")
            identifiers.add(spec.process_id)
            if spec.enabled:
                for target in write_targets(spec, self.ctx):
                    if target in targets:
                        raise ProcessDefinitionError(
                            f"{spec.process_id}: exclusive target {target!r} is already owned by {targets[target]!r}"
                        )
                    targets[target] = spec.process_id
            candidates.append(spec)
        published = set(self.macro) | {
            target.removeprefix("macro:")
            for target in targets
            if target.startswith("macro:")
        }
        for spec in candidates:
            dependencies = set(
                spec.config.get("macro_elasticities")
                or spec.config.get("macro_sensitivity")
                or {}
            )
            if (
                spec.kind == "market_network"
                and spec.config.get("cost_elasticity", 0.18) != 0
            ):
                dependencies.add("cost_index")
            if spec.enabled and dependencies - published:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: unpublished macro dependencies: {sorted(dependencies - published)}"
                )
        for spec in candidates:
            self._install_spec(spec)

    def _configure_regional_impacts(self) -> None:
        config = self.profiles.get("regional_impact")
        if config is None:
            self.regional_impact_layers = RegionalImpactLayers(False, False)
            self.regional_impact_profiles = {}
            self.regional_area_bindings = {}
            return
        if (
            not isinstance(config, dict)
            or not {"layers", "profiles"} <= set(config)
            or set(config) - {"layers", "profiles", "area_bindings"}
        ):
            raise ProcessDefinitionError(
                "profiles.regional_impact requires layers/profiles and optional area_bindings"
            )
        layers = config["layers"]
        if not isinstance(layers, dict) or set(layers) != {
            "macro_enabled",
            "meso_enabled",
        }:
            raise ProcessDefinitionError(
                "regional impact layers require macro_enabled and meso_enabled"
            )
        try:
            parsed_layers = RegionalImpactLayers(
                layers["macro_enabled"], layers["meso_enabled"]
            )
        except (TypeError, ValueError) as exc:
            raise ProcessDefinitionError(str(exc)) from exc
        rows = config["profiles"]
        if not isinstance(rows, list) or not rows:
            raise ProcessDefinitionError(
                "regional impact profiles must be a non-empty array"
            )
        try:
            profiles = tuple((RegionalImpactProfile.from_mapping(row) for row in rows))
        except (TypeError, ValueError) as exc:
            raise ProcessDefinitionError(str(exc)) from exc
        areas = tuple((profile.area for profile in profiles))
        if len(areas) != len(set(areas)):
            raise ProcessDefinitionError(
                "regional impact profiles must have unique areas"
            )
        bindings = config.get("area_bindings", {})
        if not isinstance(bindings, dict):
            raise ProcessDefinitionError("regional area_bindings must be an object")
        for area, selector in bindings.items():
            if area not in areas or not isinstance(selector, dict) or (not selector):
                raise ProcessDefinitionError(
                    "regional area binding requires a declared area and selector"
                )
            if set(selector) - {
                "place_ids",
                "geography_bundle_refs",
                "cities",
                "districts",
                "kinds",
            }:
                raise ProcessDefinitionError("unknown regional geographic selector")
            if any(
                (
                    not isinstance(values, list)
                    or not values
                    or any(
                        (not isinstance(value, str) or not value for value in values)
                    )
                    for values in selector.values()
                )
            ):
                raise ProcessDefinitionError(
                    "regional selector values must be nonempty string arrays"
                )
        self.regional_area_bindings = deepcopy(bindings)
        self.regional_impact_layers = parsed_layers
        self.regional_impact_profiles = {profile.area: profile for profile in profiles}

    def _on_hazard_observation(self, event: Event) -> None:
        if self.ctx.kernel.replaying_events:
            return
        if not self.regional_impact_layers.macro_enabled:
            return
        area = event.payload.get("area")
        profile = self.regional_impact_profiles.get(area)
        if profile is None:
            raise ProcessDefinitionError(
                f"no regional impact profile owns hazard area {area!r}"
            )
        outputs = derive_regional_drivers_for_layers(
            event,
            ledger=self.ctx.kernel.causal_dispatch_ledger(),
            profile=profile,
            layers=self.regional_impact_layers,
        )
        for output in outputs:
            self.ctx.bus.publish(output)

    def _on_regional_driver_changed(self, event: Event) -> None:
        component, value_field = regional_driver_component(event.type)
        area = str(event.payload["area"])
        factor = f"regional:{area.removeprefix('area:')}:{component}"
        self.macro[factor] = {
            "value": float(event.payload[value_field]),
            "unit": "ratio",
            "area": area,
            "component": component,
            "profile_ref": str(event.payload["profile_ref"]),
            "updated_at_sec": event.at_sec,
            "process_id": "process:regional-impact",
            "event_id": event.event_id,
            "causal_node_ref": event.causal_node_ref,
        }
        if self.regional_impact_layers.meso_enabled:
            owners = [
                owner
                for _, owner in sorted(self.regional_owners.items())
                if event.type in owner.regional_driver_event_types
            ]
            if not owners:
                raise ProcessDefinitionError(
                    f"no regional resource owner for {event.type}"
                )
            for owner in owners:
                receipts = dispatch_regional_drivers_if_enabled(
                    (event,), layers=self.regional_impact_layers, owner=owner
                )
                self.regional_receipts[f"{owner.owner_ref}:{area}:{component}"] = list(
                    receipts
                )

    def install_external_driver_plan(self, plan: Any) -> None:
        """Install only the typed output of ExternalDriverCompilerRegistry."""
        from .causal_schedule import ExternalDriverPlanBundle

        if not isinstance(plan, ExternalDriverPlanBundle):
            raise ProcessDefinitionError(
                "external driver installation requires ExternalDriverPlanBundle"
            )
        for schedule in plan.schedules:
            if (
                self.external_driver_plans.require(schedule.graph.graph_ref)
                != schedule.graph
            ):
                raise ProcessDefinitionError(
                    "external driver plan is not registered to this host"
                )
        specs_before = dict(self.specs)
        runtime_before = deepcopy(self.runtime)
        digests_before = list(self.external_driver_plan_digests)
        try:
            for spec in plan.process_specs():
                self._install_spec(spec)
            self.external_driver_plan_digests.append(plan.digest())
        except Exception:
            self.specs = specs_before
            self.runtime = runtime_before
            self.external_driver_plan_digests = digests_before
            raise

    def _install_spec(self, spec: ProcessSpec) -> None:
        evaluator_for(spec.kind)
        if spec.process_id in self.specs:
            raise ProcessDefinitionError(f"duplicate process_id: {spec.process_id}")
        self._validate_spec(spec)
        self.specs[spec.process_id] = spec
        macro_values = {
            factor: float(value["value"]) for factor, value in self.macro.items()
        }
        initial_state, initialization = initial_state_for(
            spec, self._view_for(spec), macro_values, self.ctx.clock.seconds()
        )
        self.runtime[spec.process_id] = {
            "tick": 0,
            "next_due_sec": spec.start_sec if spec.enabled else None,
            "enabled": spec.enabled,
            "state": initial_state,
            "initialization": initialization,
            "last_committed_sec": None,
        }
        seeded = (
            initial_state.get("values", {})
            if spec.kind == "coupled_macro"
            else {
                str(
                    spec.config.get("factor", spec.config.get("factor_id", ""))
                ): initial_state.get("last_value")
            }
            if spec.kind == "macro_signal"
            else {}
        )
        for factor, value in seeded.items():
            if factor and value is not None:
                self.macro.setdefault(
                    factor,
                    {
                        "value": float(value),
                        "updated_at_sec": self.ctx.clock.seconds(),
                        "process_id": spec.process_id,
                    },
                )

    def _validate_spec(self, spec: ProcessSpec) -> None:
        from .contracts import validate_parameters

        validate_parameters(spec)
        cfg = spec.config
        required: dict[str, tuple[str, ...]] = {
            "aggregate_demand": ("target_ref",),
            "supply_arrival": ("target_ref",),
            "market_pricing": ("area", "category"),
            "institution_workload": ("service_id",),
            "traffic_flow": (),
            "traffic_assignment": (),
            "macro_signal": (),
            "coupled_macro": ("factors",),
            "market_network": (),
            "risk_hazard": (),
            "information_publication": ("source_ref", "topic"),
            "resource_flow": ("target_ref",),
            "policy_transition": ("policy",),
            "network_diffusion": ("layer_id", "origin_ref", "target_refs"),
            "external_observation": ("event_type", "payload"),
        }
        missing = [
            key
            for key in required.get(spec.kind, ())
            if not str(cfg.get(key, "")).strip()
        ]
        if spec.kind == "institution_workload" and (
            not (cfg.get("institution_ref") or cfg.get("institution_id"))
        ):
            missing.append("institution_ref")
        if spec.kind == "traffic_flow" and (
            not (cfg.get("edge_ids") or cfg.get("network_edge_refs"))
        ):
            missing.append("edge_ids")
        if spec.kind == "macro_signal" and (
            not (cfg.get("factor") or cfg.get("factor_id"))
        ):
            missing.append("factor")
        if spec.kind == "network_diffusion" and (not cfg.get("target_refs")):
            missing.append("target_refs")
        if spec.kind == "policy_transition":
            policy = cfg.get("policy") or {}
            if not all(
                (
                    str(policy.get(key, "")).strip()
                    for key in ("policy_id", "name", "policy_kind")
                )
            ):
                missing.append("policy.policy_id/name/policy_kind")
        if missing:
            raise ProcessDefinitionError(
                f"{spec.process_id}: missing process fields: {', '.join(sorted(set(missing)))}"
            )
        validate_scientific_spec(spec)
        if spec.kind == "external_observation":
            if set(cfg) != {"event_type", "payload"}:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: external observation config must contain only event_type and payload"
                )
            event_type = cfg["event_type"]
            payload_config = cfg["payload"]
            if (
                not isinstance(event_type, str)
                or not event_type
                or event_type != event_type.strip()
            ):
                raise ProcessDefinitionError(
                    f"{spec.process_id}: event_type must be an exact non-empty string"
                )
            if not isinstance(payload_config, dict) or any(
                (not isinstance(key, str) for key in payload_config)
            ):
                raise ProcessDefinitionError(
                    f"{spec.process_id}: payload must be an explicit string-keyed object"
                )
            if not self.ctx.bus.contracts.is_external_driver_only(event_type):
                raise ProcessDefinitionError(
                    f"{spec.process_id}: {event_type!r} is not classified external-driver-only"
                )
            payload = external_observation_payload(payload_config)
            try:
                self.ctx.bus.contracts.normalize(
                    Event(event_type, payload, "system:external-driver", "world"),
                    require_causal_role=CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY,
                )
            except (TypeError, ValueError) as exc:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: invalid external observation contract: {exc}"
                ) from exc
        self._validate_bindings(spec)

    @staticmethod
    def _unknown_reference(
        spec: ProcessSpec, field: str, reference: str, target_kind: str
    ) -> ProcessDefinitionError:
        return ProcessDefinitionError(
            f"{spec.process_id}: {field} references unknown {target_kind} {reference!r}"
        )

    def _validate_bindings(self, spec: ProcessSpec) -> None:
        """Resolve every closed-world process reference before time can start."""
        cfg = spec.config
        if spec.kind in {"aggregate_demand", "supply_arrival"}:
            target_ref = str(cfg.get("target_ref", ""))
            if target_ref.startswith("resource-account:"):
                if spec.kind != "aggregate_demand":
                    raise ProcessDefinitionError(
                        f"{spec.process_id}: supply_arrival requires an inventory target"
                    )
                account_ref = target_ref.removeprefix("resource-account:")
                if account_ref not in self.ctx.get_system("resources").accounts:
                    raise self._unknown_reference(
                        spec, "target_ref", target_ref, "resource account"
                    )
            else:
                item_id = target_ref.removeprefix("inventory:")
                if item_id not in self.ctx.get_system("inventory").items:
                    raise self._unknown_reference(
                        spec, "target_ref", target_ref, "inventory item"
                    )
            market_ref = cfg.get("market_ref") or {}
            if isinstance(market_ref, str) and market_ref.startswith("market:"):
                parts = market_ref.split(":", 2)
                market_ref = (
                    {"area": parts[1], "category": parts[2]} if len(parts) == 3 else {}
                )
            if market_ref:
                area = str(market_ref.get("area", ""))
                category = str(market_ref.get("category", ""))
                if category not in self.ctx.get_system("market").market.get(area, {}):
                    raise self._unknown_reference(
                        spec, "market_ref", f"market:{area}:{category}", "market cell"
                    )
        elif spec.kind == "market_pricing":
            area = str(cfg.get("area", ""))
            category = str(cfg.get("category", ""))
            if category not in self.ctx.get_system("market").market.get(area, {}):
                raise self._unknown_reference(
                    spec, "area/category", f"market:{area}:{category}", "market cell"
                )
        elif spec.kind == "traffic_flow":
            edges = self.ctx.get_system("networks").edges
            for value in cfg.get("edge_ids") or cfg.get("network_edge_refs") or []:
                edge_id = str(value).removeprefix("network-edge:")
                if edge_id not in edges:
                    raise self._unknown_reference(
                        spec, "edge_ids", str(value), "network edge"
                    )
        elif spec.kind == "traffic_assignment":
            geography = self.ctx.get_system("geography")
            traffic = self.ctx.get_system("traffic")
            declared = list(cfg.get("od_pairs") or [])
            base = list(geography.demand_data().get("od_pairs") or [])
            pairs = (
                [*base, *declared]
                if cfg.get("include_base_demand")
                else declared or base
            )
            if not pairs:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: traffic_assignment has no OD demand"
                )
            for index, pair in enumerate(pairs):
                if not isinstance(pair, dict):
                    raise ProcessDefinitionError(
                        f"{spec.process_id}: od_pairs[{index}] must be an object"
                    )
                for field in ("origin", "destination"):
                    place_id = str(pair.get(field, ""))
                    if not geography.place(place_id):
                        raise self._unknown_reference(
                            spec,
                            f"od_pairs[{index}].{field}",
                            place_id,
                            "geography place",
                        )
                if not traffic.assignment_view([pair]):
                    raise ProcessDefinitionError(
                        f"{spec.process_id}: od_pairs[{index}] has no routable path"
                    )
        elif spec.kind == "institution_workload":
            institution_id = str(
                cfg.get("institution_ref", cfg.get("institution_id", ""))
            ).removeprefix("institution:")
            institution = self.ctx.get_system("institutions").institutions.get(
                institution_id
            )
            if institution is None:
                raise self._unknown_reference(
                    spec, "institution_ref", institution_id, "institution"
                )
            service_id = str(cfg.get("service_id", ""))
            if service_id not in institution.get("services", {}):
                raise self._unknown_reference(
                    spec, "service_id", service_id, "institution service"
                )
        elif spec.kind == "information_publication":
            source_ref = str(cfg.get("source_ref", ""))
            if source_ref not in self.ctx.get_system("information").sources:
                raise self._unknown_reference(
                    spec, "source_ref", source_ref, "information source"
                )
        elif spec.kind == "resource_flow":
            account_ref = str(cfg.get("target_ref", "")).removeprefix(
                "resource-account:"
            )
            if account_ref not in self.ctx.get_system("resources").accounts:
                raise self._unknown_reference(
                    spec, "target_ref", account_ref, "resource account"
                )
        elif spec.kind == "network_diffusion":
            networks = self.ctx.get_system("networks")
            layer_id = str(cfg.get("layer_id", ""))
            if layer_id not in networks.layers:
                raise self._unknown_reference(
                    spec, "layer_id", layer_id, "network layer"
                )
            for field, values in (
                ("origin_ref", [cfg.get("origin_ref")]),
                ("target_refs", cfg.get("target_refs") or []),
            ):
                for value in values:
                    node_id = str(value)
                    if node_id not in networks.nodes:
                        raise self._unknown_reference(
                            spec, field, node_id, "network node"
                        )
        if spec.kind == "external_observation" and self.ctx.has_system("geography"):
            payload = dict(cfg.get("payload") or {})
            areas = [payload.get("area")]
            for field in ("areas", "nearby_areas"):
                value = payload.get(field) or []
                areas.extend(value if isinstance(value, list) else [value])
            geography = self.ctx.get_system("geography")
            city = geography.city_identity() or {}
            known_areas = {
                "*",
                str(city.get("city_id", "")),
                *self.ctx.get_system("spatial").places,
                *self.ctx.get_system("market").market,
                *self.ctx.get_system("environment").conditions,
            }
            for area in (str(value) for value in areas if value):
                physical_area = area.removeprefix("area:")
                if area not in known_areas and physical_area not in known_areas:
                    raise self._unknown_reference(
                        spec, "payload.area", area, "world area"
                    )

    def next_wakeup_sec(self, now_sec: int | None = None) -> int | None:
        del now_sec
        values = [
            int(row["next_due_sec"])
            for row in self.runtime.values()
            if row.get("enabled") and row.get("next_due_sec") is not None
        ]
        return min(values) if values else None

    def run_due(self, now_sec: int) -> int:
        executed = 0
        while True:
            due = sorted(
                (
                    process_id
                    for process_id, row in self.runtime.items()
                    if row.get("enabled")
                    and row.get("next_due_sec") is not None
                    and (int(row["next_due_sec"]) <= now_sec)
                ),
                key=lambda process_id: (
                    int(self.runtime[process_id]["next_due_sec"]),
                    _KIND_PRIORITY.get(self.specs[process_id].kind, 100),
                    process_id,
                ),
            )
            if not due:
                return executed
            for process_id in due:
                self._run_one(process_id, now_sec)
                executed += 1
                if executed >= self._MAX_PROCESSES_PER_MOMENT:
                    raise self.ctx.kernel.fail_stop(
                        "background_process_limit",
                        "simulation",
                        message="background process cascade exceeded safety limit",
                        details={"now_sec": now_sec, "executed": executed},
                    )

    def _run_one(self, process_id: str, now_sec: int) -> None:
        spec = self.specs[process_id]
        runtime = self.runtime[process_id]
        tick = int(runtime.get("tick", 0))
        moment = self.ctx.clock.at(now_sec)
        context = ProcessContext(
            spec=spec,
            now_sec=now_sec,
            tick=tick,
            hour=moment.hour,
            weekday=moment.weekday(),
            seed=int(self.ctx.rng.seed),
            state=deepcopy(runtime.get("state") or {}),
            macro={
                factor: float(value["value"]) for factor, value in self.macro.items()
            },
            view=self._view_for(spec),
        )
        decision = evaluator_for(spec.kind)(context)
        next_due = (
            None
            if decision.disable
            else now_sec + int(decision.next_interval_sec or spec.interval_sec)
        )
        commands = [
            self._stable_command(command, process_id, tick, index)
            for index, command in enumerate(decision.commands)
        ]
        commands.append(
            CommandEnvelope(
                "simulation.process.commit",
                {
                    "process_id": process_id,
                    "tick": tick,
                    "at_sec": now_sec,
                    "next_due_sec": next_due,
                    "enabled": not decision.disable,
                    "state": deepcopy(decision.next_state),
                    "sample": deepcopy(decision.sample),
                    "command_kinds": [command.kind for command in commands],
                },
                source="system:simulation",
                aggregate_ref=f"simulation-process:{process_id}",
                command_id=self._stable_id(process_id, tick, "commit"),
            )
        )
        result = self.ctx.kernel.execute_batch(
            tuple(commands), request_id=f"simulation:{process_id}:{tick}"
        )
        if not result.ok:
            raise RuntimeError(
                f"background process {process_id!r} failed: {result.error_code}: {result.result.get('message', '')}"
            )

    @staticmethod
    def _stable_id(process_id: str, tick: int, suffix: str) -> str:
        raw = f"{process_id}:{tick}:{suffix}".encode()
        return f"sim-{hashlib.sha256(raw).hexdigest()[:28]}"

    def _stable_command(
        self, command: CommandEnvelope, process_id: str, tick: int, index: int
    ) -> CommandEnvelope:
        return replace(
            command,
            command_id=self._stable_id(process_id, tick, str(index)),
            correlation_id=command.correlation_id or f"simulation:{process_id}:{tick}",
        )

    def _view_for(self, spec: ProcessSpec) -> dict[str, Any]:
        cfg = spec.config
        view: dict[str, Any] = {}
        if spec.kind in {"aggregate_demand", "supply_arrival"}:
            target = str(cfg.get("target_ref", ""))
            entity_id = (
                target.split(":", 1)[1] if target.startswith("inventory:") else target
            )
            inventory = self.ctx.get_system("inventory")
            view["inventory"] = deepcopy(inventory.items.get(entity_id))
            market_ref = cfg.get("market_ref") or {}
            if isinstance(market_ref, str) and market_ref.startswith("market:"):
                parts = market_ref.split(":", 2)
                market_ref = (
                    {"area": parts[1], "category": parts[2]} if len(parts) == 3 else {}
                )
            if market_ref:
                view["market"] = deepcopy(
                    self.ctx.get_system("market").get_market_state(
                        str(market_ref.get("area", "")),
                        str(market_ref.get("category", "")),
                    )
                )
        elif spec.kind == "market_network":
            view["market_cells"] = deepcopy(self.ctx.get_system("market").market)
        elif spec.kind == "market_pricing":
            view["market"] = deepcopy(
                self.ctx.get_system("market").get_market_state(
                    str(cfg.get("area", "")), str(cfg.get("category", ""))
                )
            ) or {"area": cfg.get("area", ""), "category": cfg.get("category", "")}
        elif spec.kind == "traffic_flow":
            network = self.ctx.get_system("networks")
            ids = cfg.get("edge_ids") or cfg.get("network_edge_refs") or []
            view["edges"] = {
                str(edge_id).removeprefix("network-edge:"): deepcopy(
                    network.edges.get(str(edge_id).removeprefix("network-edge:"))
                )
                for edge_id in ids
                if network.edges.get(str(edge_id).removeprefix("network-edge:"))
            }
        elif spec.kind == "traffic_assignment":
            geography = self.ctx.get_system("geography")
            traffic = self.ctx.get_system("traffic")
            declared = deepcopy(cfg.get("od_pairs") or [])
            base = deepcopy(geography.demand_data().get("od_pairs") or [])
            od_pairs = (
                [*base, *declared]
                if cfg.get("include_base_demand")
                else declared or base
            )
            view["routes"] = traffic.assignment_view(od_pairs)
            view["links"] = {
                link_id: {"capacity_vph": capacity}
                for link_id, capacity in geography.link_capacities().items()
            }
        elif spec.kind == "institution_workload":
            institution_id = str(
                cfg.get("institution_ref", cfg.get("institution_id", ""))
            ).removeprefix("institution:")
            institution = self.ctx.get_system("institutions").institutions.get(
                institution_id
            )
            view["service"] = deepcopy(
                (institution or {})
                .get("services", {})
                .get(str(cfg.get("service_id", "")))
            )
            now = self.ctx.clock.seconds()
            last = self.runtime.get(spec.process_id, {}).get("last_committed_sec")
            view["service_window"] = self.ctx.get_system(
                "institutions"
            ).background_service_window(
                institution_id, str(cfg["service_id"]), max(0, int(last or 0)), now
            )
        elif spec.kind == "resource_flow":
            account_ref = str(cfg.get("target_ref", "")).removeprefix(
                "resource-account:"
            )
            view["resource_account"] = deepcopy(
                self.ctx.get_system("resources").accounts.get(account_ref)
            )
        return view

    def _plan_process_commit(self, command) -> CommandPlan:
        payload = command.payload
        process_id = str(payload.get("process_id", ""))
        runtime = self.runtime.get(process_id)
        if runtime is None:
            raise CommandRejected("simulation_process_not_found", "unknown process")
        if int(payload.get("tick", -1)) != int(runtime.get("tick", 0)):
            raise CommandRejected("simulation_tick_conflict", "process tick is stale")
        return CommandPlan(
            {"process_id": process_id, "tick": payload["tick"], "status": "committed"},
            (
                Event(
                    "SimulationProcessCommitted",
                    dict(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"simulation-process:{process_id}",),
        )

    def _on_process_committed(self, event: Event) -> None:
        payload = event.payload
        process_id = str(payload["process_id"])
        row = self.runtime[process_id]
        self.runtime[process_id] = {
            **row,
            "tick": int(payload["tick"]) + 1,
            "next_due_sec": payload.get("next_due_sec"),
            "enabled": bool(payload.get("enabled", True)),
            "state": deepcopy(payload.get("state") or {}),
            "last_committed_sec": int(payload["at_sec"]),
        }
        self.samples.append(
            {
                "process_id": process_id,
                "kind": self.specs[process_id].kind,
                "tick": int(payload["tick"]),
                "at_sec": int(payload["at_sec"]),
                "sample": deepcopy(payload.get("sample") or {}),
                "command_kinds": list(payload.get("command_kinds") or []),
            }
        )
        if len(self.samples) > 10000:
            del self.samples[:-10000]

    def _on_cost_index_changed(self, event: Event) -> None:
        area = str(event.payload["area"])
        index = str(event.payload["index"])
        value = float(event.payload["value"])
        factors = [f"cost_index:{area}:{index}"]
        if index == "cost_index":
            factors.append("cost_index")
        for factor in factors:
            self._publish(
                Event(
                    "MacroSignalUpdated",
                    {
                        "factor": factor,
                        "value": value,
                        "area": area,
                        "index": index,
                        "source_event_id": event.event_id,
                    },
                    "system:simulation",
                    CATEGORY_SYSTEM,
                )
            )

    def _on_labor_availability_changed(self, event: Event) -> None:
        area = str(event.payload["area"])
        sector = str(event.payload["sector"])
        self._publish(
            Event(
                "MacroSignalUpdated",
                {
                    "factor": f"labor_availability:{area}:{sector}",
                    "value": float(event.payload["availability"]),
                    "area": area,
                    "sector": sector,
                    "source_event_id": event.event_id,
                },
                "system:simulation",
                CATEGORY_SYSTEM,
            )
        )

    def _plan_macro_set(self, command) -> CommandPlan:
        factor = str(command.payload.get("factor", "")).strip()
        value = float(command.payload.get("value", 0))
        if not factor or not -1000000 <= value <= 1000000:
            raise CommandRejected("invalid_macro_signal", "invalid factor or value")
        return CommandPlan(
            {"factor": factor, "value": value},
            (
                Event(
                    "MacroSignalUpdated",
                    {
                        "factor": factor,
                        "value": value,
                        "process_id": str(command.payload.get("process_id", "")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"macro:{factor}",),
        )

    def _on_macro_updated(self, event: Event) -> None:
        self.macro[str(event.payload["factor"])] = {
            "value": float(event.payload["value"]),
            "updated_at_sec": event.at_sec,
            "process_id": str(event.payload.get("process_id", "")),
        }

    def _check_invariants(self) -> None:
        if set(self.specs) != set(self.runtime):
            raise ValueError("simulation manifest/runtime mismatch")
        for process_id, row in self.runtime.items():
            if int(row.get("tick", -1)) < 0:
                raise ValueError(f"negative simulation tick: {process_id}")
            due = row.get("next_due_sec")
            if due is not None and int(due) < 0:
                raise ValueError(f"negative simulation wakeup: {process_id}")
        for factor, row in self.macro.items():
            if not factor.startswith("regional:"):
                continue
            if (
                row.get("unit") != "ratio"
                or not 0 <= float(row.get("value", -1)) <= 1
                or (not row.get("event_id"))
                or (not row.get("causal_node_ref"))
            ):
                raise ValueError(f"invalid committed regional macro driver: {factor}")

    def transaction_checkpoint(self):
        runtime = dict(self.runtime)
        macro = dict(self.macro)
        samples = list(self.samples)
        receipts = dict(self.regional_receipts)

        def restore():
            self.runtime = runtime
            self.macro = macro
            self.samples = samples
            self.regional_receipts = receipts

        return (restore, None)

    def snapshot(self) -> dict[str, Any]:
        return {
            "schema_id": self.schema_id,
            "specs": {key: value.as_dict() for key, value in self.specs.items()},
            "runtime": deepcopy(self.runtime),
            "macro": deepcopy(self.macro),
            "samples": deepcopy(self.samples),
            "profiles": deepcopy(self.profiles),
            "external_driver_plan_digests": list(self.external_driver_plan_digests),
            "regional_receipts": deepcopy(self.regional_receipts),
        }

    def restore(self, state: dict[str, Any]) -> None:
        self.specs = {
            key: ProcessSpec(**deepcopy(value))
            for key, value in state.get("specs", {}).items()
        }
        self.runtime = deepcopy(state.get("runtime", {}))
        self.macro = deepcopy(state.get("macro", {}))
        self.samples = deepcopy(state.get("samples", []))
        self.regional_receipts = deepcopy(state["regional_receipts"])
        self.profiles = deepcopy(state.get("profiles", {}))
        self._configure_regional_impacts()
        digests = state.get("external_driver_plan_digests")
        if not isinstance(digests, list) or any(
            (not isinstance(item, str) or not item for item in digests)
        ):
            raise ValueError(
                "simulation snapshot requires external_driver_plan_digests"
            )
        self.external_driver_plan_digests = list(digests)
