"""Public Python API for trusted World Engine content packages.

Authors import this package; runtime objects are supplied by World Engine.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable


class PluginError(ValueError):
    """An actionable package or business failure, suitable for build diagnostics."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        path: str = "",
        retryable: bool = False,
        details: dict | None = None,
    ):
        super().__init__(message)
        self.code, self.message = code, message
        self.path, self.retryable = path, retryable
        self.details = dict(details or {})

    def as_dict(self) -> dict:
        return dict(
            code=self.code,
            message=self.message,
            path=self.path,
            retryable=self.retryable,
            details=self.details,
        )


@dataclass(frozen=True)
class Request:
    name: str
    payload: dict[str, Any]
    actor_id: str = ""
    request_id: str = ""
    idempotency_key: str = ""


@dataclass(frozen=True)
class Event:
    type: str
    payload: dict[str, Any]
    event_id: str = ""
    world_time_sec: int = 0
    commit_seq: int = -1
    correlation_id: str = ""
    causation_id: str = ""
    producer: str = ""
    producer_instance_id: str = ""
    delivery_id: str = ""
    attempt: int = 1


@dataclass(frozen=True)
class Timer:
    key: str
    handler: str
    payload: dict[str, Any]
    at_sec: int


@dataclass(frozen=True)
class Response:
    """A receipt from an independently committed service request."""

    request_id: str
    key: str
    provider_instance_id: str
    operation: str
    status: str
    result: dict[str, Any]
    error: dict[str, Any]
    commit_seq: int


@dataclass(frozen=True)
class Record:
    key: str
    data: dict[str, Any]
    revision: int


@dataclass(frozen=True)
class HandlerSpec:
    handler: Callable
    input_schema: dict | None = None
    output_schema: dict | None = None


class Plugin:
    """Declarations collected by a package factory; no World internals required."""

    def __init__(self):
        self.queries: dict[str, HandlerSpec] = {}
        self.commands: dict[str, HandlerSpec] = {}
        self.views: dict[str, dict] = {}
        self.events: dict[str, HandlerSpec] = {}
        self.timers: dict[str, HandlerSpec] = {}
        self.responses: dict[str, HandlerSpec] = {}
        self.records: dict[str, dict] = {}
        self.record_evidence: dict[str, dict] = {}
        self.event_schemas: dict[str, dict] = {}
        self.event_options: dict[str, dict] = {}
        self.offline_transactions: dict[str, dict] = {}
        self.initializer: HandlerSpec | None = None

    def _register(self, table, name, input_schema=None, output_schema=None):
        def decorate(fn):
            if not name or name in table:
                raise PluginError(
                    "duplicate_handler", f"Duplicate or empty handler: {name}"
                )
            table[name] = HandlerSpec(fn, input_schema, output_schema)
            return fn

        return decorate

    def query(self, name, *, input_schema=None, output_schema=None):
        return self._register(self.queries, name, input_schema, output_schema)

    def view(
        self, name, *, source_name, output_schema, input_schema=None, observation=None
    ):
        """Declare a resident-facing read model with an explicit output contract.

        Backend queries remain available through ctx.query. App clients can only read
        views; the runtime owns projection, delivery delay and consumer-specific caches.
        """

        def decorate(fn):
            inputs = (
                {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                }
                if input_schema is None
                else input_schema
            )
            self._register(self.queries, name, inputs, output_schema)(fn)
            self.views[name] = {
                "source_name": source_name,
                "observation": deepcopy({} if observation is None else observation),
            }
            return fn

        return decorate

    def command(self, name, *, input_schema=None, output_schema=None):
        return self._register(self.commands, name, input_schema, output_schema)

    def on_event(self, event_type):
        """Handle a business signal with an explicit binding.event_subscriptions rule.

        Canonical owners declare available scopes and fields. Cross-instance
        package signals additionally require the publisher's event_grants.
        """
        return self._register(self.events, event_type)

    def on_timer(self, name):
        return self._register(self.timers, name)

    def on_response(self, name):
        return self._register(self.responses, name)

    def initialize(self):
        def decorate(fn):
            if self.initializer is not None:
                raise PluginError(
                    "duplicate_initializer", "Only one initializer may be registered"
                )
            self.initializer = HandlerSpec(fn)
            return fn

        return decorate

    def record(self, name: str, schema: dict):
        if name in self.records:
            raise PluginError("duplicate_record", name)
        self.records[name] = schema
        return self

    def evidence(
        self,
        record_name: str,
        *,
        subject_field: str,
        claims: list[str],
        valid_when: dict,
        valid_from_field: str = "",
        valid_until_field: str = "",
    ):
        """Export owner-verified record versions; issuer is the installed identity."""
        if record_name in self.record_evidence:
            raise PluginError("duplicate_record_evidence", record_name)
        self.record_evidence[record_name] = deepcopy(
            dict(
                subject_field=subject_field,
                claims=claims,
                valid_when=valid_when,
                valid_from_field=valid_from_field,
                valid_until_field=valid_until_field,
            )
        )
        return self

    def offline_transaction(
        self, command: str, *, title: str, presence: str, materials: list[dict]
    ):
        """Declare that ``command`` is an offline/in-person business transaction.

        The user (principal Actor only) performs it through their own device
        channel; the physical steps are abstracted. ``presence`` is
        ``in_person`` (counter visit, wet signature) or ``own_device`` (scan with
        the user's phone, SMS code). Each material is
        ``{key, label, kind: document|evidence, evidence, missing_reason}``;
        ``evidence`` is ``{kind, issuer_ref, claims?}`` for owner-verified
        evidence and ``None`` for a document in the user's scope for this App.
        The command handler calls
        ``ctx.personal_device.perform("offline_transaction", {"transaction":
        command, "terms": ..., "materials": ...}, action_id=...)`` and decides
        the business outcome itself; a missing material is rejected with
        ``missing_reason``. Grants follow ``binding.actor_grants``.
        """
        from .offline import validate_declaration

        if not command or command in self.offline_transactions:
            raise PluginError("duplicate_offline_transaction", command)
        try:
            self.offline_transactions[command] = validate_declaration(
                command,
                {"title": title, "presence": presence, "materials": materials},
            )
        except ValueError as error:
            raise PluginError("invalid_offline_transaction", str(error)) from error
        return self

    def event(
        self,
        name: str,
        schema: dict,
        *,
        projectable: bool = False,
        audience: dict | None = None,
    ):
        if name in self.event_schemas:
            raise PluginError("duplicate_event", name)
        self.event_schemas[name] = schema
        if projectable or audience is not None:
            normalized_audience = {}
            if audience is not None:
                for key, value in audience.items():
                    if isinstance(value, (tuple, set)):
                        normalized_audience[key] = list(value)
                    else:
                        normalized_audience[key] = deepcopy(value)
            self.event_options[name] = {
                "projectable": bool(projectable),
                "audience": normalized_audience,
            }
        return self


__all__ = [
    "Plugin",
    "PluginError",
    "Request",
    "Event",
    "Timer",
    "Response",
    "Record",
    "HandlerSpec",
]
