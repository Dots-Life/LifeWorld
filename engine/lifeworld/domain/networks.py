"""Typed multi-layer networks for transport, supply, social, service, and information flow."""

from __future__ import annotations

import heapq
from copy import deepcopy
from math import ceil
from typing import Any

from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest

_LAYER_KINDS = {"transport", "social", "family", "work", "supply", "service", "information", "contact"}


class NetworkSystem(BaseSystem):
    name = "networks"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.layers: dict[str, dict[str, Any]] = {}
        self.nodes: dict[str, dict[str, Any]] = {}
        self.edges: dict[str, dict[str, Any]] = {}
        self.deliveries: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        for event_type, handler in (
            ("NetworkLayerDefined", self._on_layer),
            ("NetworkNodeRegistered", self._on_node),
            ("NetworkEdgeConnected", self._on_edge),
            ("NetworkEdgeConditionChanged", self._on_condition),
            ("TrafficFrameCommitted", self._on_traffic_frame),
            ("NetworkFrameCommitted", self._on_frame),
            ("NetworkSignalDelivered", self._on_delivered),
            ("RelationshipRegistered", self._on_relationship_registered),
            ("RelationshipEnded", self._on_relationship_ended),
        ):
            self.ctx.bus.subscribe(event_type, handler, subscriber_name=self.name, priority=6)
        registry = self.ctx.kernel.registry
        registry.register_command("network.layer.define", self._plan_layer)
        registry.register_command("network.node.register", self._plan_node)
        registry.register_command("network.edge.connect", self._plan_edge)
        registry.register_command("network.edge.condition", self._plan_condition)
        registry.register_command("network.frame.commit", self._plan_frame)
        registry.register_command("network.signal.propagate", self._plan_propagate)
        registry.register_command("network.signal.deliver", self._plan_deliver)
        registry.register_query("network.route.read", self._query_route)
        registry.register_query("network.neighbors.read", self._query_neighbors)
        registry.register_query("network.signal.inbox", self._query_inbox)
        registry.register_invariant("network_edges", self._check_invariants)

    def define_layer(
        self,
        layer_id: str,
        kind: str,
        *,
        propagation_speed: float = 1.0,
        default_capacity: float = 1.0,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        if kind not in _LAYER_KINDS:
            raise ValueError(f"unknown network layer kind: {kind}")
        self.layers[layer_id] = {
            "layer_id": layer_id,
            "kind": kind,
            "propagation_speed": max(0.000001, float(propagation_speed)),
            "default_capacity": max(0.000001, float(default_capacity)),
            "attributes": deepcopy(attributes or {}),
            "active": True,
        }

    def add_node(self, node_id: str, kind: str, attributes: dict[str, Any] | None = None) -> None:
        self.nodes[node_id] = {"node_id": node_id, "kind": kind, "attributes": deepcopy(attributes or {}), "active": True}

    def connect(
        self,
        edge_id: str,
        layer_id: str,
        origin_ref: str,
        destination_ref: str,
        *,
        directed: bool = False,
        distance: float = 1.0,
        capacity: float | None = None,
        reliability: float = 1.0,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        layer = self.layers[layer_id]
        self.edges[edge_id] = {
            "edge_id": edge_id,
            "layer_id": layer_id,
            "origin_ref": origin_ref,
            "destination_ref": destination_ref,
            "directed": bool(directed),
            "distance": max(0.0, float(distance)),
            "capacity": max(0.000001, float(capacity if capacity is not None else layer["default_capacity"])),
            "load": 0.0,
            "background_load": 0.0,
            "load_effects": {},
            "reliability": max(0.0, min(1.0, float(reliability))),
            "attributes": deepcopy(attributes or {}),
            "active": True,
        }

    def add_relationship_link(
        self,
        relationship_id: str,
        subject_ref: str,
        related_ref: str,
        kind: str,
        *,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """Initialize topology owned here from a relationship fact.

        Called by this owner's event reducer at runtime, or explicitly by a
        world-data builder during initialization. It never mutates the source
        relationship and does not create a second relationship lifecycle.
        """
        attributes = attributes or {}
        layer_kind = (
            "family" if kind in {"family", "parent", "child", "spouse", "guardian"}
            else "work" if kind in {"colleague", "manager", "employee", "professional"}
            else "social"
        )
        layer_id = f"relationships:{layer_kind}"
        if layer_id not in self.layers:
            self.define_layer(layer_id, layer_kind, propagation_speed=1000000, default_capacity=100)
        for node_id in (subject_ref, related_ref):
            if node_id not in self.nodes:
                self.add_node(node_id, "actor")
        self.connect(
            f"relationship:{relationship_id}",
            layer_id,
            subject_ref,
            related_ref,
            reliability=float(attributes.get("trust", 0.8)),
            capacity=float(attributes.get("attention_capacity", 10)),
            attributes={"relationship_id": relationship_id, "kind": kind},
        )

    def _on_relationship_registered(self, event):
        payload = event.payload
        self.add_relationship_link(
            str(payload["relationship_id"]),
            str(payload["subject_ref"]),
            str(payload["related_ref"]),
            str(payload["kind"]),
            attributes=dict(payload.get("attributes") or {}),
        )

    def _on_relationship_ended(self, event):
        edge_id = f"relationship:{event.payload['relationship_id']}"
        self.edges[edge_id]["active"] = False

    def route(self, layer_id: str, origin_ref: str, destination_ref: str) -> dict[str, Any] | None:
        if layer_id not in self.layers or origin_ref not in self.nodes or destination_ref not in self.nodes:
            return None
        distances = {origin_ref: 0.0}
        reliability = {origin_ref: 1.0}
        previous: dict[str, tuple[str, str]] = {}
        queue = [(0.0, origin_ref)]
        while queue:
            cost, node = heapq.heappop(queue)
            if cost != distances.get(node):
                continue
            if node == destination_ref:
                break
            for neighbor, edge in self._neighbors(layer_id, node):
                if not edge["active"] or edge["reliability"] <= 0:
                    continue
                edge_cost = self._edge_delay_sec(edge)
                candidate = cost + edge_cost
                if candidate < distances.get(neighbor, float("inf")):
                    distances[neighbor] = candidate
                    reliability[neighbor] = reliability[node] * edge["reliability"]
                    previous[neighbor] = (node, edge["edge_id"])
                    heapq.heappush(queue, (candidate, neighbor))
        if destination_ref not in distances:
            return None
        nodes = [destination_ref]
        edges = []
        while nodes[-1] != origin_ref:
            parent, edge_id = previous[nodes[-1]]
            nodes.append(parent)
            edges.append(edge_id)
        nodes.reverse()
        edges.reverse()
        physical_distance = sum(self.edges[edge_id]["distance"] for edge_id in edges)
        delay_sec = ceil(sum(self._edge_delay_sec(self.edges[edge_id]) for edge_id in edges))
        utilizations = [
            self.edges[edge_id]["load"] / self.edges[edge_id]["capacity"] for edge_id in edges
        ]
        return {
            "layer_id": layer_id,
            "origin_ref": origin_ref,
            "destination_ref": destination_ref,
            "nodes": nodes,
            "edges": edges,
            "distance": physical_distance,
            "weighted_cost": round(distances[destination_ref], 6),
            "delay_sec": max(1, delay_sec),
            "max_utilization": round(max(utilizations, default=0.0), 6),
            "reliability": round(reliability[destination_ref], 6),
        }

    def _edge_delay_sec(self, edge: dict[str, Any]) -> float:
        """BPR travel time; capacity overflow creates delay, not teleport failure."""
        layer = self.layers[edge["layer_id"]]
        attributes = edge.get("attributes") or {}
        free_flow = float(
            attributes.get(
                "free_flow_sec",
                edge["distance"] / layer["propagation_speed"],
            )
        )
        utilization = max(0.0, float(edge["load"]) / float(edge["capacity"]))
        alpha = max(0.0, float(attributes.get("bpr_alpha", 0.15)))
        beta = max(1.0, float(attributes.get("bpr_beta", 4.0)))
        return max(0.000001, free_flow) * (1 + alpha * utilization ** beta)

    def _neighbors(self, layer_id: str, node_id: str):
        for edge in self.edges.values():
            if edge["layer_id"] != layer_id:
                continue
            if edge["origin_ref"] == node_id:
                yield edge["destination_ref"], edge
            elif not edge["directed"] and edge["destination_ref"] == node_id:
                yield edge["origin_ref"], edge

    def _plan_layer(self, command):
        payload = command.payload
        layer_id = str(payload.get("layer_id", ""))
        kind = str(payload.get("kind", ""))
        if not layer_id or kind not in _LAYER_KINDS:
            raise CommandRejected("invalid_network_layer", "valid layer id and kind required")
        return CommandPlan(
            {"layer_id": layer_id},
            (Event("NetworkLayerDefined", dict(payload), command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"network-layer:{layer_id}",),
        )

    def _plan_node(self, command):
        node_id = str(command.payload.get("node_id", ""))
        if not node_id:
            raise CommandRejected("invalid_network_node", "node id required")
        return CommandPlan(
            {"node_id": node_id},
            (Event("NetworkNodeRegistered", dict(command.payload), command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"network-node:{node_id}",),
        )

    def _plan_edge(self, command):
        payload = command.payload
        edge_id = str(payload.get("edge_id", ""))
        layer_id = str(payload.get("layer_id", ""))
        origin = str(payload.get("origin_ref", ""))
        destination = str(payload.get("destination_ref", ""))
        if not edge_id or layer_id not in self.layers or origin not in self.nodes or destination not in self.nodes:
            raise CommandRejected("invalid_network_edge", "known layer and endpoints required")
        return CommandPlan(
            {"edge_id": edge_id},
            (Event("NetworkEdgeConnected", dict(payload), command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"network-edge:{edge_id}",),
        )

    def _plan_condition(self, command):
        edge_id = str(command.payload.get("edge_id", ""))
        edge = self.edges.get(edge_id)
        if edge is None:
            raise CommandRejected("network_edge_not_found", "edge unavailable")
        changes = dict(command.payload.get("changes") or {})
        allowed = {"capacity", "load", "reliability", "active", "attributes"}
        if any(key not in allowed for key in changes):
            raise CommandRejected("invalid_network_condition", "unsupported edge condition")
        return CommandPlan(
            {"edge_id": edge_id, "status": "updated"},
            (Event("NetworkEdgeConditionChanged", {"edge_id": edge_id, "changes": changes,
             "component": str(command.payload.get("component", "")),
             "effect_id": str(command.payload.get("effect_id", "")),
             "cause": str(command.payload.get("cause", ""))}, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"network-edge:{edge_id}",),
        )

    def _plan_frame(self, command):
        """Atomically preflight all background road conditions in a frame."""
        raw = command.payload.get("edges")
        if not isinstance(raw, dict) or not raw:
            raise CommandRejected("invalid_network_frame", "edges must be a non-empty object")
        edges = {}
        for edge_id, value in sorted(raw.items(), key=lambda item: str(item[0])):
            edge_id = str(edge_id)
            if edge_id not in self.edges:
                raise CommandRejected("network_edge_not_found", f"unknown edge: {edge_id}")
            if not isinstance(value, dict):
                raise CommandRejected("invalid_network_frame", "edge values must be objects")
            changes = dict(value)
            allowed = {"capacity", "load", "reliability", "active", "attributes", "component", "effect_id"}
            if set(changes) - allowed:
                raise CommandRejected("invalid_network_frame", "unsupported edge condition")
            if "load" in changes and float(changes["load"]) < 0:
                raise CommandRejected("invalid_network_frame", "load cannot be negative")
            edges[edge_id] = changes
        return CommandPlan(
            {"edge_count": len(edges)},
            (Event("NetworkFrameCommitted", {
                "edges": edges,
                "bucket_sec": int(command.payload.get("bucket_sec", self.ctx.clock.seconds())),
                "cause": str(command.payload.get("cause", "background")),
            }, command.source, CATEGORY_SYSTEM),),
            changed_refs=tuple(f"network-edge:{edge_id}" for edge_id in edges),
        )

    def _plan_propagate(self, command):
        payload = command.payload
        layer_id = str(payload.get("layer_id", ""))
        origin = str(payload.get("origin_ref", ""))
        targets = list(dict.fromkeys(str(value) for value in payload.get("target_refs", []) if str(value)))
        if not targets and payload.get("target_ref"):
            targets = [str(payload["target_ref"])]
        if layer_id not in self.layers or origin not in self.nodes or not targets:
            raise CommandRejected("invalid_network_signal", "known layer, origin, and targets required")
        signal_id = str(payload.get("signal_id") or f"signal-{command.command_id[:12]}")
        schedules = []
        routes = []
        for target in targets:
            route = self.route(layer_id, origin, target)
            if route is None:
                continue
            routes.append(route)
            schedules.append(
                ScheduleRequest(
                    self.ctx.clock.seconds() + route["delay_sec"],
                    CommandEnvelope(
                        "network.signal.deliver",
                        {
                            "signal_id": signal_id,
                            "layer_id": layer_id,
                            "origin_ref": origin,
                            "target_ref": target,
                            "topic": str(payload.get("topic", "signal")),
                            "payload": dict(payload.get("payload") or {}),
                            "route": route,
                            "confidence": float(payload.get("confidence", 1.0)) * route["reliability"],
                        },
                        source="system:networks",
                        aggregate_ref=f"network-signal:{signal_id}:{target}",
                    ),
                    self.name,
                    priority=80,
                    dedupe_key=f"network-signal:{signal_id}:{target}",
                )
            )
        if not routes:
            raise CommandRejected("network_unreachable", "no target is reachable")
        return CommandPlan(
            {"signal_id": signal_id, "routes": routes, "status": "propagating"},
            (
                Event(
                    "NetworkSignalPropagated",
                    {"signal_id": signal_id, "layer_id": layer_id, "origin_ref": origin, "target_refs": [row["destination_ref"] for row in routes], "topic": str(payload.get("topic", "signal"))},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            tuple(schedules),
            changed_refs=tuple(f"network-signal:{signal_id}:{row['destination_ref']}" for row in routes),
        )

    def _plan_deliver(self, command):
        payload = command.payload
        return CommandPlan(
            {"signal_id": payload["signal_id"], "target_ref": payload["target_ref"], "status": "delivered"},
            (Event("NetworkSignalDelivered", dict(payload), command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"network-signal:{payload['signal_id']}:{payload['target_ref']}",),
        )

    def _on_layer(self, event):
        payload = event.payload
        self.define_layer(
            payload["layer_id"],
            payload["kind"],
            propagation_speed=float(payload.get("propagation_speed", 1.0)),
            default_capacity=float(payload.get("default_capacity", 1.0)),
            attributes=dict(payload.get("attributes") or {}),
        )

    def _on_node(self, event):
        self.add_node(event.payload["node_id"], str(event.payload.get("kind", "entity")), dict(event.payload.get("attributes") or {}))

    def _on_edge(self, event):
        payload = event.payload
        self.connect(
            payload["edge_id"],
            payload["layer_id"],
            payload["origin_ref"],
            payload["destination_ref"],
            directed=bool(payload.get("directed", False)),
            distance=float(payload.get("distance", 1.0)),
            capacity=payload.get("capacity"),
            reliability=float(payload.get("reliability", 1.0)),
            attributes=dict(payload.get("attributes") or {}),
        )

    def _on_condition(self, event):
        edge = self.edges[event.payload["edge_id"]]
        component = str(event.payload.get("component", ""))
        changes = event.payload["changes"]
        for key, value in changes.items():
            if key == "attributes":
                edge["attributes"].update(deepcopy(value))
            elif key == "load" and component == "effect":
                effect_id = str(event.payload.get("effect_id") or event.event_id)
                edge.setdefault("load_effects", {})[effect_id] = max(0.0, float(value))
                self._recompute_edge_load(edge)
            elif key == "load" and component == "background":
                edge["background_load"] = max(0.0, float(value))
                self._recompute_edge_load(edge)
            elif key in {"capacity", "load", "reliability"}:
                edge[key] = float(value)
            else:
                edge[key] = bool(value)

    def _on_traffic_frame(self, event):
        """Project one atomic traffic frame onto the authoritative road graph."""
        loads = event.payload.get("background_loads", event.payload.get("link_loads", {}))
        for edge_id, value in loads.items():
            edge = self.edges.get(str(edge_id))
            if edge is None:
                continue
            edge["background_load"] = max(0.0, float(value))
            self._recompute_edge_load(edge)

    @staticmethod
    def _recompute_edge_load(edge: dict[str, Any]) -> None:
        edge["load"] = max(0.0, float(edge.get("background_load", edge.get("load", 0.0))) + sum(
            float(value) for value in (edge.get("load_effects") or {}).values()
        ))

    def _on_frame(self, event):
        for edge_id, value in event.payload["edges"].items():
            edge = self.edges.get(str(edge_id))
            if edge is None:
                continue
            component = str(value.get("component", "background"))
            if "load" in value and component == "background":
                edge["background_load"] = max(0.0, float(value["load"]))
                self._recompute_edge_load(edge)
            elif "load" in value and component == "effect":
                effect_id = str(value.get("effect_id") or event.event_id)
                edge.setdefault("load_effects", {})[effect_id] = max(0.0, float(value["load"]))
                self._recompute_edge_load(edge)
            for key, change in value.items():
                if key not in {"load", "component", "effect_id"}:
                    if key == "attributes":
                        edge["attributes"].update(deepcopy(change))
                    elif key in {"capacity", "reliability"}:
                        edge[key] = float(change)
                    elif key == "active":
                        edge[key] = bool(change)

    def _on_delivered(self, event):
        payload = event.payload
        key = f"{payload['signal_id']}|{payload['target_ref']}"
        self.deliveries[key] = {**deepcopy(payload), "delivered_at_sec": event.at_sec}

    def _query_route(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        return {"route": self.route(str(payload.get("layer_id", "")), str(payload.get("origin_ref", "")), str(payload.get("destination_ref", "")))}

    def _query_neighbors(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        layer_id = str(payload.get("layer_id", ""))
        node_id = str(payload.get("node_id", ""))
        return {"neighbors": [{"node_id": neighbor, "edge": deepcopy(edge)} for neighbor, edge in self._neighbors(layer_id, node_id)]}

    def _query_inbox(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        target = str(payload.get("target_ref", actor_ref))
        if target != actor_ref:
            return {"signals": []}
        topic = str(payload.get("topic", ""))
        return {"signals": [deepcopy(value) for value in self.deliveries.values() if value["target_ref"] == target and (not topic or value["topic"] == topic)]}

    def _check_invariants(self):
        for edge in self.edges.values():
            if edge["layer_id"] not in self.layers or edge["origin_ref"] not in self.nodes or edge["destination_ref"] not in self.nodes:
                raise ValueError(f"dangling network edge: {edge['edge_id']}")
            if edge["capacity"] <= 0 or edge["load"] < 0 or not 0 <= edge["reliability"] <= 1:
                raise ValueError(f"invalid network edge state: {edge['edge_id']}")

    def snapshot(self):
        return {
            "layers": deepcopy(self.layers),
            "nodes": deepcopy(self.nodes),
            "edges": deepcopy(self.edges),
            "deliveries": deepcopy(self.deliveries),
        }

    def restore(self, state):
        self.layers = deepcopy(state.get("layers", {}))
        self.nodes = deepcopy(state.get("nodes", {}))
        self.edges = deepcopy(state.get("edges", {}))
        for edge in self.edges.values():
            edge.setdefault("background_load", float(edge.get("load", 0.0)))
            edge.setdefault("load_effects", {})
            self._recompute_edge_load(edge)
        self.deliveries = deepcopy(state.get("deliveries", {}))
