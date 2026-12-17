"""Content-owned observation sequences over engine-owned external input contracts.

Profiles contain bounded timing and business observations. Tasks select profiles
and bind places/time windows; they cannot supply raw events or derived outcomes.
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Mapping

from ..core.causality import CAUSAL_ENVELOPE_FIELDS, CAUSAL_GRAPH_SCHEMA_ID
from ..core.event_contracts import build_builtin_event_registry
from .causal_schedule import _closed, _range, _sample_int
from .scenario_premise import ProfiledExternalSituation, ScenarioPremiseError, _ref

OBSERVATION_PROFILE_SCHEMA_ID = 'lifeworld.external-driver.observation-profile'
_BINDINGS = frozenset({'area_ref', 'place_ref', 'occurred_at', 'occurrence_ref', 'situation_ref'})
_RESERVED = frozenset((*CAUSAL_ENVELOPE_FIELDS, 'causal_derivation', 'process_id', 'source'))


@dataclass(frozen=True)
class ObservationStage:
    stage_id: str
    event_type: str
    delay_range: tuple[int, int]
    payload: dict[str, Any]
    bindings: dict[str, str]

    @classmethod
    def from_mapping(cls, value, *, event_contracts):
        row = _closed(value, required=('stage_id', 'event_type', 'delay_after_previous_sec', 'payload', 'bindings'), context='observation stage')
        stage_id = row['stage_id']
        if not isinstance(stage_id, str) or not stage_id or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in stage_id):
            raise ScenarioPremiseError('stage_id must be a lowercase identifier')
        event_type = row['event_type']
        if not isinstance(event_type, str) or not event_contracts.is_external_driver_only(event_type):
            raise ScenarioPremiseError('observation profiles require an external-driver-only event contract')
        payload, bindings = row['payload'], row['bindings']
        if not isinstance(payload, dict) or not isinstance(bindings, dict):
            raise ScenarioPremiseError('observation payload and bindings must be objects')
        if any(not isinstance(key, str) for key in (*payload, *bindings)):
            raise ScenarioPremiseError('observation fields must be strings')
        if (set(payload) | set(bindings)) & _RESERVED or set(payload) & set(bindings):
            raise ScenarioPremiseError('observation fields must not override compiler provenance or each other')
        if any(not isinstance(token, str) or token not in _BINDINGS for token in bindings.values()):
            raise ScenarioPremiseError('unknown premise observation binding')
        time_fields = {'observed_at', 'reported_at', 'published_at'}
        expected_times = time_fields & set(event_contracts.require(event_type).payload_schema.required)
        if any(bindings.get(field) != 'occurred_at' for field in expected_times):
            raise ScenarioPremiseError('observation timestamps must bind to occurred_at')
        delay = _range(row['delay_after_previous_sec'], field_name='observation delay', integer=True,
                       minimum_floor=0, maximum_ceiling=31 * 86400)
        try:
            json.dumps(payload, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ScenarioPremiseError('observation payload must be finite JSON') from exc
        return cls(stage_id, event_type, delay, deepcopy(payload), dict(bindings))


@dataclass(frozen=True)
class ObservationProfile:
    profile_ref: str
    source_ref: str
    source_name: str
    stages: tuple[ObservationStage, ...]

    @classmethod
    def from_mapping(cls, value):
        row = _closed(value, required=('schema_id', 'profile_ref', 'source_ref', 'source_name', 'stages'), context='observation profile')
        if row['schema_id'] != OBSERVATION_PROFILE_SCHEMA_ID:
            raise ScenarioPremiseError('invalid observation profile schema_id')
        profile_ref = _ref(row['profile_ref'], field_name='profile_ref', prefix='scenario-profile:')
        source_ref = _ref(row['source_ref'], field_name='source_ref', prefix='source:')
        source_name = row['source_name']
        if not isinstance(source_name, str) or not source_name.strip() or source_name != source_name.strip():
            raise ScenarioPremiseError('source_name must be a nonempty display name')
        rows = row['stages']
        if not isinstance(rows, list) or not 1 <= len(rows) <= 256:
            raise ScenarioPremiseError('observation profile requires 1..256 stages')
        event_contracts = build_builtin_event_registry()
        stages = tuple(ObservationStage.from_mapping(item, event_contracts=event_contracts) for item in rows)
        if len({stage.stage_id for stage in stages}) != len(stages):
            raise ScenarioPremiseError('observation stage_id values must be unique')
        if any(stage.delay_range[0] < 1 for stage in stages[1:]):
            raise ScenarioPremiseError('follow-up observation delays must be positive')
        return cls(profile_ref, source_ref, source_name, stages)


class ObservationProfileCompiler:
    compiler_ref = 'domain-compiler:observation-profile'
    element_types = ('profiled_external_situation',)

    def __init__(self, profiles):
        self._profiles = {}
        for profile in profiles:
            if profile.profile_ref in self._profiles:
                raise ScenarioPremiseError(f'duplicate observation profile_ref: {profile.profile_ref}')
            self._profiles[profile.profile_ref] = profile
        if not self._profiles:
            raise ScenarioPremiseError('observation compiler requires profiles')

    def compile(self, premise, elements, *, seed):
        return tuple(self._compile_element(premise, element, seed) for element in elements)

    def _compile_element(self, premise, element, seed):
        if not isinstance(element, ProfiledExternalSituation) or element.element_type not in self.element_types:
            raise ScenarioPremiseError('observation compiler requires a profiled external situation')
        profile = self._profiles.get(element.profile_ref)
        if profile is None:
            raise ScenarioPremiseError(f'{element.element_ref}: unknown observation profile {element.profile_ref}')
        window = premise.require_window(element.time_window_ref)
        if window.starts_at.microsecond or window.ends_at.microsecond:
            raise ScenarioPremiseError('observation windows must resolve to whole seconds')
        if sum(stage.delay_range[1] for stage in profile.stages) > window.duration_sec:
            raise ScenarioPremiseError('observation profile exceeds premise time window')
        identity = {'premise_ref': premise.premise_ref, 'element_ref': element.element_ref, 'profile_ref': profile.profile_ref}
        suffix = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:20]
        graph_ref = f'causal-graph:observations-{suffix}'
        elapsed = 0
        nodes = []
        for stage in profile.stages:
            delay = _sample_int(seed, identity={**identity, 'stage': stage.stage_id},
                                minimum=stage.delay_range[0], maximum=stage.delay_range[1])
            elapsed += delay
            node_ref = f'causal-node:observations-{suffix}-{stage.stage_id}'
            values = {
                'occurred_at': (window.starts_at + timedelta(seconds=elapsed)).isoformat(),
                'occurrence_ref': f'observation:{suffix}:{stage.stage_id}',
                'situation_ref': f'situation:{suffix}',
            }
            for token, prefix in (('area_ref', 'area:'), ('place_ref', 'place:')):
                if token in stage.bindings.values():
                    refs = [ref for ref in element.place_refs if ref.startswith(prefix)]
                    if len(refs) != 1:
                        raise ScenarioPremiseError(f'{element.element_ref}: {token} requires exactly one {prefix} reference')
                    values[token] = refs[0]
            payload = deepcopy(stage.payload)
            payload.update({field: values[token] for field, token in stage.bindings.items()})
            payload['source'] = profile.source_name
            nodes.append({
                'causal_graph_ref': graph_ref, 'causal_node_ref': node_ref,
                # Time order does not assert that one observation caused another.
                'root_causal_node_refs': [node_ref],
                'parent_causal_node_refs': [node_ref],
                'causal_correlation_refs': [f'causal-correlation:observations-{suffix}-{stage.stage_id}'],
                'source_ref': profile.source_ref, 'event_type': stage.event_type,
                'payload': payload, 'delay': {'minimum_sec': elapsed, 'maximum_sec': elapsed},
            })
        return {
            'schema_id': CAUSAL_GRAPH_SCHEMA_ID, 'graph_ref': graph_ref,
            'starts_at': window.starts_at.isoformat(), 'horizon_sec': window.duration_sec,
            'sources': [{'source_ref': profile.source_ref, 'kind': 'world_data', 'producer_system': 'external-driver'}],
            'nodes': nodes,
        }
