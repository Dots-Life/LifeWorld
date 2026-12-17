"""Compile explicit package view contracts; backend grants are not projections."""
from copy import deepcopy

from worldengine_sdk import PluginError
from lifeworld.authoring.schema import validate_schema

_FIELDS = {'refresh_delay_sec', 'ttl_sec', 'allowed_fields', 'denied_fields', 'max_results'}


def _policy(value, fields):
    if type(value) is not dict or set(value) - _FIELDS:
        raise PluginError('invalid_view_contract', 'unknown or malformed observation policy')
    for key, item in value.items():
        if key in {'allowed_fields', 'denied_fields'}:
            if type(item) is not list or any(type(field) is not str or field not in fields for field in item) or len(set(item)) != len(item):
                raise PluginError('invalid_view_contract', f'{key} must name unique declared output fields')
        elif type(item) is not int or item < 0 or item > 365 * 86400:
            raise PluginError('invalid_view_contract', f'{key} must be a bounded nonnegative integer')
    return deepcopy(value)


def compile_view_policies(plugin, binding):
    overrides = binding.get('view_constraints', {})
    if type(overrides) is not dict or set(overrides) - set(plugin.views):
        raise PluginError('invalid_view_contract', 'view_constraints must name declared package views')
    query_constraints = binding.get('query_constraints', {})
    if type(query_constraints) is not dict:
        raise PluginError('invalid_view_contract', 'query_constraints must be an object')
    if any(type(row) is dict and 'observation' in row for row in query_constraints.values()):
        raise PluginError('invalid_view_contract', 'backend query constraints cannot define observations; use view_constraints')
    result = {}
    for name, view in plugin.views.items():
        schema = plugin.queries[name].output_schema
        if type(schema) is not dict or schema.get('type') != 'object' or schema.get('additionalProperties') is not False:
            raise PluginError('invalid_view_contract', f'{name} requires a closed object output_schema')
        validate_schema(schema, path=f'views/{name}/output')
        inputs = plugin.queries[name].input_schema
        if type(inputs) is not dict or inputs.get('type') != 'object' or inputs.get('additionalProperties') is not False:
            raise PluginError('invalid_view_contract', f'{name} requires a closed object input_schema')
        validate_schema(inputs, path=f'views/{name}/input')
        source = view['source_name']
        if type(source) is not str or not source.strip() or source != source.strip():
            raise PluginError('invalid_view_contract', f'{name} requires a public source_name')
        fields = set(schema.get('properties', {}))
        declared, scoped = _policy(view['observation'], fields), _policy(overrides.get(name, {}), fields)
        allowed = set(declared.get('allowed_fields', fields)) & set(scoped.get('allowed_fields', fields))
        denied = set(declared.get('denied_fields', [])) | set(scoped.get('denied_fields', [])) | (fields - allowed)
        policy = {
            'source_id': source,
            'refresh_delay_sec': max(declared.get('refresh_delay_sec', 0), scoped.get('refresh_delay_sec', 0)),
            'ttl_sec': min(declared.get('ttl_sec', 300), scoped.get('ttl_sec', declared.get('ttl_sec', 300))),
            'allowed_fields': sorted(allowed), 'denied_fields': sorted(denied), 'include_metadata': False,
        }
        limits = [row['max_results'] for row in (declared, scoped) if 'max_results' in row]
        if limits:
            policy['max_results'] = min(limits)
        result[name] = policy
    return result
