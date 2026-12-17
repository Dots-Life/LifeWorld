"""Request-local namespace support for the Responses-to-Chat bridge.

Chat providers receive readable ``namespace__function`` names, with deterministic
bounded aliases for long namespaced identities. Native Responses providers never
enter this bridge. Ambiguous names fail before a provider request; model output
is admitted only by exact match against the request's original identities.
"""

from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Literal, TypedDict

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from litellm.exceptions import APIError, BadRequestError

JsonObject = dict[str, JsonValue]
ResponseMode = Literal["stream", "non_stream"]
ErrorCode = Literal["undeclared_function", "unexpected_namespace"]
_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)
_JSON_OBJECTS: TypeAdapter[list[JsonObject]] = TypeAdapter(list[JsonObject])
_JSON_VALUE: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
_OBJECT_LIST: TypeAdapter[list[object]] = TypeAdapter(list[object])
_OBJECT_MAP: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])
_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")


class ToolIdentityEvidence(TypedDict):
    namespace: str
    name: str


class MappingEvidence(TypedDict):
    declared_provider_names: list[str]
    provider_aliases: dict[str, ToolIdentityEvidence]


class NamespaceProtocolError(BadRequestError):
    def __init__(self, message: str) -> None:
        super().__init__(message=message, model="", llm_provider="responses_bridge")


class ModelOutputToolError(APIError):
    category = "model_output_tool_rejection"

    def __init__(
        self,
        *,
        code: ErrorCode,
        name: str,
        namespace: str | None,
        mapping: MappingEvidence,
        provider_output: JsonObject,
        response_mode: ResponseMode,
        model: str = "",
        llm_provider: str = "responses_bridge",
    ) -> None:
        super().__init__(
            status_code=502,
            message=f"Responses bridge rejected model tool output ({code}): {name!r}",
            model=model,
            llm_provider=llm_provider,
        )
        self.code = code
        self.name = name
        self.namespace = namespace
        self.mapping = deepcopy(mapping)
        self.provider_output = deepcopy(provider_output)
        self.response_mode = response_mode

    def evidence(self) -> JsonObject:
        return {"code": self.code, "name": self.name, "namespace": self.namespace}


class _NamespaceDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: Literal["namespace"]
    name: str
    description: str | None = None
    tools: list[JsonObject]


class _FunctionDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: Literal["function"]
    name: str
    description: str | None = None
    parameters: JsonObject | None = None
    strict: bool | None = None
    cache_control: JsonObject | None = None
    defer_loading: bool | None = None
    allowed_callers: list[str] | None = None
    input_examples: list[JsonObject] | None = None


def _field(value: object, key: str) -> object:
    if not isinstance(value, dict):
        return None
    return _OBJECT_MAP.validate_python(value, strict=True).get(key)


@dataclass(frozen=True, slots=True)
class _Identity:
    namespace: str | None
    name: str

    @property
    def provider_name(self) -> str:
        readable = f"{self.namespace}__{self.name}" if self.namespace is not None else self.name
        if self.namespace is None or len(readable) <= 64:
            return readable
        identity = json.dumps((self.namespace, self.name), separators=(",", ":")).encode()
        return readable[:30] + "__" + sha256(identity).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class _Entry:
    identity: _Identity
    declared: bool


def _identity(value: JsonObject) -> _Identity:
    name, namespace = value.get("name"), value.get("namespace")
    if not isinstance(name, str) or not name:
        raise NamespaceProtocolError("Function name must be a nonempty string")
    if namespace is not None and (not isinstance(namespace, str) or not namespace):
        raise NamespaceProtocolError("Function namespace must be a nonempty string")
    identity = _Identity(namespace, name)
    if (
        not _NAME.fullmatch(name)
        or (namespace is not None and not _NAME.fullmatch(namespace))
        or len(identity.provider_name) > 64
    ):
        raise NamespaceProtocolError(
            "Function identity must use Chat name characters; unnamespaced names must have at most 64 characters"
        )
    return identity


@dataclass(frozen=True, slots=True)
class NamespaceToolMapping:
    _entries: tuple[_Entry, ...]
    _original_tools_json: str
    _original_choice_json: str
    _encoded_tools_json: str
    _encoded_choice_json: str

    @classmethod
    def for_request(
        cls, tools: object, request_input: object, tool_choice: object = None
    ) -> "NamespaceToolMapping | None":
        # Only inspect the routing fields before validating. Input may contain
        # large image payloads; those are opaque to namespace translation.
        candidate_tools = _OBJECT_LIST.validate_python(tools, strict=True) if isinstance(tools, list) else []
        history = _OBJECT_LIST.validate_python(request_input, strict=True) if isinstance(request_input, list) else []
        has_namespace = any(
            _field(tool, "type") == "namespace" or _field(tool, "namespace") is not None for tool in candidate_tools
        )
        selectors = _field(tool_choice, "tools")
        if isinstance(selectors, list):
            has_namespace = has_namespace or any(
                _field(selector, "namespace") is not None
                for selector in _OBJECT_LIST.validate_python(selectors, strict=True)
            )
        has_namespace = has_namespace or _field(tool_choice, "namespace") is not None
        has_namespace = has_namespace or any(_field(item, "namespace") is not None for item in history)
        if not has_namespace:
            return None
        try:
            definitions = _JSON_OBJECTS.validate_python(tools or [], strict=True)
            choice = _JSON_VALUE.validate_python(tool_choice, strict=True)
            entries: dict[str, _Entry] = {}
            flattened: list[JsonObject] = []
            namespaces: set[str] = set()

            def register(identity: _Identity, declared: bool) -> None:
                previous = entries.get(identity.provider_name)
                if previous is not None:
                    if previous.identity != identity or (declared and previous.declared):
                        raise NamespaceProtocolError(
                            "Duplicate or ambiguous provider tool name: " + identity.provider_name
                        )
                    return
                entries[identity.provider_name] = _Entry(identity, declared)

            for tool in definitions:
                if tool.get("type") != "namespace":
                    if tool.get("type") == "function":
                        if tool.get("namespace") is not None:
                            raise NamespaceProtocolError("Function declarations must use a namespace container")
                        register(_identity(tool), True)
                    flattened.append(deepcopy(tool))
                    continue
                namespace = _NamespaceDefinition.model_validate(tool)
                if not namespace.name or namespace.name in namespaces:
                    raise NamespaceProtocolError("Duplicate or empty namespace")
                namespaces.add(namespace.name)
                for child in namespace.tools:
                    if child.get("type") != "function" or "namespace" in child:
                        raise NamespaceProtocolError("Namespaces support function children only")
                    _FunctionDefinition.model_validate(child)
                    identity = _identity({**child, "namespace": namespace.name})
                    register(identity, True)
                    encoded = deepcopy(child)
                    encoded["name"] = identity.provider_name
                    description = child.get("description")
                    if description is not None and not isinstance(description, str):
                        raise NamespaceProtocolError("Function description must be a string")
                    if namespace.description:
                        encoded["description"] = namespace.description + ("\n\n" + description if description else "")
                    flattened.append(encoded)
            for item in history:
                if _field(item, "namespace") is not None and _field(item, "type") != "function_call":
                    raise NamespaceProtocolError("Namespace history supports function_call items only")
                if _field(item, "type") == "function_call":
                    register(_identity(_JSON_OBJECT.validate_python(item, strict=True)), False)

            encoded_choice = deepcopy(choice)
            if isinstance(choice, dict) and "namespace" in choice and choice.get("type") != "function":
                raise NamespaceProtocolError("Unsupported namespaced tool choice")
            if isinstance(choice, dict) and choice.get("type") in ("function", "allowed_tools"):
                selectors = [choice] if choice.get("type") == "function" else choice.get("tools")
                if not isinstance(selectors, list) or not selectors:
                    raise NamespaceProtocolError("Tool choice must select declared functions")
                selected: set[str] = set()
                for selector in selectors:
                    if not isinstance(selector, dict) or selector.get("type") != "function":
                        raise NamespaceProtocolError("Tool choice must select declared functions")
                    identity = _identity(selector)
                    entry = entries.get(identity.provider_name)
                    if entry is None or not entry.declared or entry.identity != identity:
                        raise NamespaceProtocolError("Tool choice selects an undeclared function")
                    selected.add(identity.provider_name)
                if choice.get("type") == "function":
                    encoded_choice = {"type": "function", "name": next(iter(selected))}
                else:
                    mode = choice.get("mode", "auto")
                    if mode not in ("auto", "required"):
                        raise NamespaceProtocolError("allowed_tools mode must be auto or required")
                    encoded_choice = mode
                    flattened = [tool for tool in flattened if tool.get("name") in selected]
                    entries = {
                        name: _Entry(entry.identity, entry.declared and name in selected)
                        for name, entry in entries.items()
                    }
            return cls(
                tuple(entries.values()),
                json.dumps(definitions),
                json.dumps(choice),
                json.dumps(flattened),
                json.dumps(encoded_choice),
            )
        except ValidationError as exc:
            raise NamespaceProtocolError("Invalid namespace tool declaration or history") from exc

    def evidence(self) -> MappingEvidence:
        return {
            "declared_provider_names": sorted(
                entry.identity.provider_name for entry in self._entries if entry.declared
            ),
            "provider_aliases": {
                entry.identity.provider_name: {"namespace": entry.identity.namespace, "name": entry.identity.name}
                for entry in self._entries
                if entry.declared and entry.identity.namespace is not None
            },
        }

    def encoded_tools(self) -> list[JsonObject]:
        return _JSON_OBJECTS.validate_json(self._encoded_tools_json)

    def encoded_choice(self) -> JsonValue:
        return _JSON_VALUE.validate_json(self._encoded_choice_json)

    def encode_input(self, request_input: object) -> object:
        copied = deepcopy(request_input)
        if not isinstance(copied, list):
            return copied
        items = _OBJECT_LIST.validate_python(copied, strict=True)
        encoded: list[object] = []
        for item in items:
            if _field(item, "type") == "function_call":
                call = _JSON_OBJECT.validate_python(item, strict=True)
                call["name"] = _identity(call).provider_name
                call.pop("namespace", None)
                encoded.append(call)
            else:
                encoded.append(item)
        return encoded

    def restore(self, value: object, response_mode: ResponseMode = "non_stream") -> JsonObject:
        output = _JSON_OBJECT.validate_python(value, strict=True)
        restored = deepcopy(output)

        def restore_call(item: JsonObject) -> None:
            name = item.get("name")
            namespace = item.get("namespace")
            if (
                not isinstance(name, str)
                or not name
                or (namespace is not None and (not isinstance(namespace, str) or not namespace))
            ):
                raise APIError(
                    status_code=502,
                    message="Malformed provider function identity",
                    model="",
                    llm_provider="responses_bridge",
                )
            entry = next(
                (entry for entry in self._entries if entry.declared and entry.identity.provider_name == name), None
            )
            code: ErrorCode | None = None
            if namespace is not None:
                code = "unexpected_namespace"
            elif entry is None:
                code = "undeclared_function"
            if code is not None:
                raise ModelOutputToolError(
                    code=code,
                    name=name,
                    namespace=namespace if isinstance(namespace, str) else None,
                    mapping=self.evidence(),
                    provider_output=output,
                    response_mode=response_mode,
                )
            if entry is not None:
                item["name"] = entry.identity.name
                if entry.identity.namespace is not None:
                    item["namespace"] = entry.identity.namespace

        def visit(item: JsonObject) -> None:
            kind = item.get("type")
            if kind == "function_call" or (kind == "response.function_call_arguments.done" and "name" in item):
                restore_call(item)
            nested = item.get("item")
            if kind in ("response.output_item.added", "response.output_item.done") and isinstance(nested, dict):
                visit(nested)
            response = item.get("response")
            if isinstance(response, dict) and kind in (
                "response.created",
                "response.in_progress",
                "response.completed",
            ):
                visit(response)
            if item.get("object") == "response":
                outputs = item.get("output")
                if isinstance(outputs, list):
                    for child in outputs:
                        if isinstance(child, dict):
                            visit(child)
                item["tools"] = [tool for tool in _JSON_OBJECTS.validate_json(self._original_tools_json)]
                choice = _JSON_VALUE.validate_json(self._original_choice_json)
                item["tool_choice"] = choice if choice is not None else "auto"

        visit(restored)
        return restored
