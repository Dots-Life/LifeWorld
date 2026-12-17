"""Controller-side implementation of LifeWorld's sealed CUA action space.

This intentionally mirrors the adapters/lifeworld/cua_mcp_server implementation.
The GUI and CLI never receive the privileged CUA URL; both use this whitelist.
"""

from __future__ import annotations

import asyncio
import base64
import io
import math
import shlex
from dataclasses import dataclass
from typing import Any, Literal

from PIL import Image

from harbor.environments.cua.cua_client import CuaClient, CuaCommandError

VIEWPORT_WIDTH = 1280
VIEWPORT_HEIGHT = 720
_BUTTONS = {"left", "right", "middle"}
_DIRECTIONS = {"up", "down", "left", "right"}


def _frame_metadata(data: bytes) -> tuple[int, int, Literal["image/png", "image/jpeg"]]:
    """The frame's own dimensions, for reporting what a viewer was handed."""
    with Image.open(io.BytesIO(data)) as image:
        if image.format not in {"PNG", "JPEG"}:
            raise ValueError(f"unsupported desktop frame format: {image.format}")
        return (
            image.width,
            image.height,
            "image/jpeg" if image.format == "JPEG" else "image/png",
        )


_KEY_ALIASES = {
    "ARROWUP": "up",
    "ARROWDOWN": "down",
    "ARROWLEFT": "left",
    "ARROWRIGHT": "right",
    "ArrowUp": "up",
    "ArrowDown": "down",
    "ArrowLeft": "left",
    "ArrowRight": "right",
    "control": "ctrl",
    "Control": "ctrl",
    "CONTROL": "ctrl",
    "Ctrl": "ctrl",
    "CTRL": "ctrl",
    "Shift": "shift",
    "SHIFT": "shift",
    "Alt": "alt",
    "ALT": "alt",
    "option": "alt",
    "Option": "alt",
    "meta": "cmd",
    "Meta": "cmd",
    "command": "cmd",
    "Command": "cmd",
    "win": "cmd",
    "Win": "cmd",
    "super": "cmd",
    "Super": "cmd",
    "Enter": "enter",
    "ENTER": "enter",
    "Return": "enter",
    "return": "enter",
    "Escape": "esc",
    "escape": "esc",
    "ESC": "esc",
    "Space": "space",
    "SPACE": "space",
    "Tab": "tab",
    "TAB": "tab",
    "Backspace": "backspace",
    "BACKSPACE": "backspace",
    "Delete": "delete",
    "DELETE": "delete",
    "Home": "home",
    "End": "end",
    "PageUp": "page_up",
    "pageup": "page_up",
    "PageDown": "page_down",
    "pagedown": "page_down",
    "CapsLock": "caps_lock",
    "capslock": "caps_lock",
    "Insert": "insert",
    "PrintScreen": "print_screen",
}

_XDOTOOL_KEYS = {
    "cmd": "Super_L",
    "enter": "Return",
    "esc": "Escape",
    "backspace": "BackSpace",
    "page_up": "Prior",
    "page_down": "Next",
    "caps_lock": "Caps_Lock",
    "print_screen": "Print",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "insert": "Insert",
    "delete": "Delete",
    "tab": "Tab",
    "space": "space",
}


def _object_schema(
    properties: dict[str, Any], required: list[str] | None = None
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


_KEYS_SCHEMA = {"type": "array", "items": {"type": "string"}, "minItems": 1}
_COORDINATE_SCHEMA = {
    "type": "array",
    "items": {"type": "number", "minimum": 0},
    "minItems": 2,
    "maxItems": 2,
}
_ANY_COORDINATE_SCHEMA = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 2,
    "maxItems": 2,
}


def _tool(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }


ACTION_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    _tool(
        "key",
        "Press and release one key or a key chord on the desktop.",
        _object_schema({"keys": _KEYS_SCHEMA}, ["keys"]),
    ),
    _tool(
        "key_down",
        "Press keys without releasing them.",
        _object_schema({"keys": _KEYS_SCHEMA}, ["keys"]),
    ),
    _tool(
        "key_up",
        "Release keys previously pressed with key_down.",
        _object_schema({"keys": _KEYS_SCHEMA}, ["keys"]),
    ),
    _tool(
        "type",
        "Type text into the focused desktop field.",
        _object_schema({"text": {"type": "string"}}, ["text"]),
    ),
    _tool(
        "hold_key",
        "Hold keys for up to ten seconds, then release them.",
        _object_schema(
            {
                "keys": _KEYS_SCHEMA,
                "duration": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": 10,
                },
            },
            ["keys", "duration"],
        ),
    ),
    _tool(
        "mouse_move",
        "Move the cursor in the 1280x720 screenshot viewport.",
        _object_schema({"coordinate": _COORDINATE_SCHEMA}, ["coordinate"]),
    ),
    _tool(
        "click",
        "Click a desktop mouse button, optionally at a coordinate.",
        _object_schema(
            {
                "coordinate": _COORDINATE_SCHEMA,
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "default": "left",
                },
                "clicks": {
                    "type": "integer",
                    "enum": [1, 2, 3],
                    "default": 1,
                },
            }
        ),
    ),
    _tool(
        "drag",
        "Drag from the current or supplied start to an end coordinate.",
        _object_schema(
            {
                "coordinate": _COORDINATE_SCHEMA,
                "start_coordinate": _ANY_COORDINATE_SCHEMA,
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "default": "left",
                },
            },
            ["coordinate"],
        ),
    ),
    _tool(
        "mouse_down",
        "Press a mouse button without releasing it.",
        _object_schema(
            {
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "default": "left",
                }
            }
        ),
    ),
    _tool(
        "mouse_up",
        "Release a mouse button.",
        _object_schema(
            {
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "default": "left",
                }
            }
        ),
    ),
    _tool(
        "scroll",
        "Scroll in a direction, optionally at a coordinate.",
        _object_schema(
            {
                "direction": {
                    "type": "string",
                    "enum": ["up", "down", "left", "right"],
                },
                "amount": {"type": "number"},
                "coordinate": _COORDINATE_SCHEMA,
            },
            ["direction", "amount"],
        ),
    ),
    _tool(
        "screenshot",
        "Capture the desktop in the fixed 1280x720 viewport.",
        _object_schema({}),
    ),
    _tool(
        "cursor_position",
        "Return the cursor position in the screenshot viewport.",
        _object_schema({}),
    ),
    _tool(
        "get_screen_size",
        "Return the fixed screenshot viewport dimensions.",
        _object_schema({}),
    ),
]

ACTION_NAMES = tuple(item["function"]["name"] for item in ACTION_TOOL_DEFINITIONS)


@dataclass(frozen=True)
class ActionResult:
    text: str
    image: bytes | None = None
    media_type: Literal["image/jpeg", "image/png", "image/gif", "image/webp"] | None = (
        None
    )
    structured_content: dict[str, Any] | None = None


class DesktopActionSpace:
    """Execute only the actions that the sealed CUA MCP bridge exposes."""

    def __init__(self, cua: CuaClient):
        self._cua = cua
        self._screen_size: tuple[int, int] | None = None
        self._lock = asyncio.Lock()

    async def execute(self, name: str, arguments: dict[str, Any]) -> ActionResult:
        if name not in ACTION_NAMES:
            raise ValueError(f"unknown desktop action: {name}")
        if not isinstance(arguments, dict):
            raise TypeError("action arguments must be a JSON object")
        normalized = self.validate(name, arguments)
        async with self._lock:
            return await getattr(self, f"_execute_{name}")(**normalized)

    @classmethod
    def validate(cls, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name in {"screenshot", "cursor_position", "get_screen_size"}:
            cls._only(arguments, set())
            return {}
        if name in {"key", "key_down", "key_up"}:
            cls._only(arguments, {"keys"}, required={"keys"})
            return {"keys": cls._keys(arguments["keys"])}
        if name == "type":
            cls._only(arguments, {"text"}, required={"text"})
            if not isinstance(arguments["text"], str):
                raise TypeError("text must be a string")
            return {"text": arguments["text"]}
        if name == "hold_key":
            cls._only(
                arguments,
                {"keys", "duration"},
                required={"keys", "duration"},
            )
            duration = cls._number(arguments["duration"], "duration")
            if duration <= 0 or duration > 10:
                raise ValueError("duration must be greater than 0 and at most 10")
            return {"keys": cls._keys(arguments["keys"]), "duration": duration}
        if name == "mouse_move":
            cls._only(arguments, {"coordinate"}, required={"coordinate"})
            return {"coordinate": cls._coordinate(arguments["coordinate"])}
        if name == "click":
            cls._only(arguments, {"coordinate", "button", "clicks"})
            button = arguments.get("button", "left")
            clicks = arguments.get("clicks", 1)
            cls._button(button)
            if isinstance(clicks, bool) or clicks not in {1, 2, 3}:
                raise ValueError("clicks must be 1, 2, or 3")
            result: dict[str, Any] = {"button": button, "clicks": clicks}
            if "coordinate" in arguments:
                result["coordinate"] = cls._coordinate(arguments["coordinate"])
            return result
        if name == "drag":
            cls._only(
                arguments,
                {"coordinate", "start_coordinate", "button"},
                required={"coordinate"},
            )
            button = arguments.get("button", "left")
            cls._button(button)
            result = {
                "coordinate": cls._coordinate(arguments["coordinate"]),
                "button": button,
            }
            if "start_coordinate" in arguments:
                result["start_coordinate"] = cls._coordinate(
                    arguments["start_coordinate"], nonnegative=False
                )
            return result
        if name in {"mouse_down", "mouse_up"}:
            cls._only(arguments, {"button"})
            button = arguments.get("button", "left")
            cls._button(button)
            return {"button": button}
        if name == "scroll":
            cls._only(
                arguments,
                {"direction", "amount", "coordinate"},
                required={"direction", "amount"},
            )
            direction = arguments["direction"]
            if direction not in _DIRECTIONS:
                raise ValueError("direction must be up, down, left, or right")
            result = {
                "direction": direction,
                "amount": cls._number(arguments["amount"], "amount"),
            }
            if "coordinate" in arguments:
                result["coordinate"] = cls._coordinate(arguments["coordinate"])
            return result
        raise AssertionError(f"validation is missing for {name}")

    async def _execute_key(self, *, keys: list[str]) -> ActionResult:
        await self._xdotool(
            "key",
            "--clearmodifiers",
            "+".join(self._normalize_keys(keys)),
        )
        return ActionResult(f"Pressed: {'+'.join(self._normalize_keys(keys, False))}")

    async def _execute_key_down(self, *, keys: list[str]) -> ActionResult:
        for key in self._normalize_keys(keys):
            await self._xdotool("keydown", key)
        return ActionResult(f"Key down: {'+'.join(self._normalize_keys(keys, False))}")

    async def _execute_key_up(self, *, keys: list[str]) -> ActionResult:
        for key in self._normalize_keys(keys):
            await self._xdotool("keyup", key)
        return ActionResult(f"Key up: {'+'.join(self._normalize_keys(keys, False))}")

    async def _execute_type(self, *, text: str) -> ActionResult:
        await self._xdotool(
            "type",
            "--clearmodifiers",
            "--delay",
            "1",
            "--",
            text,
            timeout=10 + math.ceil(len(text) / 1000),
        )
        preview = text[:50] + ("..." if len(text) > 50 else "")
        return ActionResult(f'Typed: "{preview}"')

    async def _execute_hold_key(
        self, *, keys: list[str], duration: float
    ) -> ActionResult:
        normalized = self._normalize_keys(keys)
        for key in normalized:
            await self._xdotool("keydown", key)
        try:
            await asyncio.sleep(duration)
        finally:
            for key in reversed(normalized):
                await self._xdotool("keyup", key)
        labels = self._normalize_keys(keys, False)
        return ActionResult(f"Held {'+'.join(labels)} for {duration}s")

    async def _execute_mouse_move(self, *, coordinate: list[float]) -> ActionResult:
        x, y = await self._to_screen(coordinate)
        await self._send("move_cursor", {"x": x, "y": y})
        return ActionResult(f"Moved cursor to [{coordinate[0]}, {coordinate[1]}]")

    async def _execute_click(
        self,
        *,
        button: str,
        clicks: int,
        coordinate: list[float] | None = None,
    ) -> ActionResult:
        absolute = await self._to_screen(coordinate) if coordinate is not None else None
        params = {"x": absolute[0], "y": absolute[1]} if absolute else {}
        if clicks == 2 and button == "left":
            await self._send("double_click", params)
        elif button == "middle":
            if absolute:
                await self._send("move_cursor", params)
            for _ in range(clicks):
                await self._send("mouse_down", {"button": "middle"})
                await self._send("mouse_up", {"button": "middle"})
        else:
            command = "right_click" if button == "right" else "left_click"
            for _ in range(clicks):
                await self._send(command, params)
        suffix = (
            f" at [{coordinate[0]}, {coordinate[1]}]" if coordinate is not None else ""
        )
        return ActionResult(f"Clicked ({button}, {clicks}x){suffix}")

    async def _execute_drag(
        self,
        *,
        coordinate: list[float],
        button: str,
        start_coordinate: list[float] | None = None,
    ) -> ActionResult:
        start = (
            await self._to_screen(start_coordinate)
            if start_coordinate is not None
            else None
        )
        end = await self._to_screen(coordinate)
        if start is not None:
            await self._send(
                "mouse_down",
                {"x": start[0], "y": start[1], "button": button},
            )
        else:
            await self._send("mouse_down", {"button": button})
        try:
            await self._send("move_cursor", {"x": end[0], "y": end[1]})
        finally:
            await self._send(
                "mouse_up",
                {"x": end[0], "y": end[1], "button": button},
            )
        start_label = (
            f"[{start_coordinate[0]}, {start_coordinate[1]}]"
            if start_coordinate is not None
            else "current"
        )
        return ActionResult(
            f"Dragged ({button}) from {start_label} to "
            f"[{coordinate[0]}, {coordinate[1]}]"
        )

    async def _execute_mouse_down(self, *, button: str) -> ActionResult:
        await self._send("mouse_down", {"button": button})
        return ActionResult(f"Mouse down: {button}")

    async def _execute_mouse_up(self, *, button: str) -> ActionResult:
        await self._send("mouse_up", {"button": button})
        return ActionResult(f"Mouse up: {button}")

    async def _execute_scroll(
        self,
        *,
        direction: str,
        amount: float,
        coordinate: list[float] | None = None,
    ) -> ActionResult:
        if coordinate is not None:
            x, y = await self._to_screen(coordinate)
            await self._send("move_cursor", {"x": x, "y": y})
        await self._send(
            "scroll_direction",
            {"direction": direction, "clicks": amount},
        )
        suffix = (
            f" at [{coordinate[0]}, {coordinate[1]}]" if coordinate is not None else ""
        )
        return ActionResult(f"Scrolled {direction} {amount}{suffix}")

    async def capture_native_frame(self) -> ActionResult:
        """One frame at the desktop's own resolution, for a human to look at.

        The action space normalises screenshots to 1280x720 because that is the
        coordinate system every agent is scored against, and it must not vary with
        whatever resolution a VM happens to boot at. A person reading the screen
        needs the opposite: the desktop is 1920x1080, so normalising throws away a
        third of the pixels and text becomes unreadable however far it is scaled up.

        So viewing gets the frame as captured, and the action space keeps its fixed
        contract. Coordinates are unaffected -- the operator's clicks are still
        expressed in the 1280x720 space, and the page scales its own pointer
        positions into it.
        """
        # The current native computer contract returns a fresh lossless frame.
        # Viewing preserves its resolution; an action normalizes it below.
        # Do not send the retired ECS JPEG options to this shared runtime.
        response = await self._send("screenshot", {})
        encoded = response.get("image_data") or response.get("content_b64")
        if not isinstance(encoded, str) or not encoded:
            raise RuntimeError("screenshot response contained no image")
        try:
            image = base64.b64decode(encoded, validate=True)
        except ValueError as error:
            raise RuntimeError("screenshot response was not valid base64") from error
        width, height, media_type = await asyncio.to_thread(_frame_metadata, image)
        return ActionResult(
            f"Frame captured at {width}x{height}",
            image=image,
            media_type=media_type,
        )

    async def _execute_screenshot(self) -> ActionResult:
        response = await self._send("screenshot", {})
        encoded = response.get("image_data") or response.get("content_b64")
        if not isinstance(encoded, str) or not encoded:
            raise RuntimeError("screenshot response contained no image")
        try:
            image = base64.b64decode(encoded, validate=True)
        except ValueError as error:
            raise RuntimeError("screenshot response was not valid base64") from error
        image = await asyncio.to_thread(self._fixed_viewport_png, image)
        return ActionResult(
            f"Screenshot captured at {VIEWPORT_WIDTH}x{VIEWPORT_HEIGHT}",
            image=image,
            media_type="image/png",
        )

    async def _execute_cursor_position(self) -> ActionResult:
        response = await self._send("get_cursor_position", {})
        position = response.get("position") or {}
        x, y = position.get("x"), position.get("y")
        if (
            not isinstance(x, (int, float))
            or isinstance(x, bool)
            or not isinstance(y, (int, float))
            or isinstance(y, bool)
        ):
            raise RuntimeError("cursor response contained no valid position")
        viewport = await self._to_viewport(float(x), float(y))
        return ActionResult(f"Cursor at [{viewport[0]}, {viewport[1]}]")

    async def _execute_get_screen_size(self) -> ActionResult:
        await self._get_screen_size()
        size = {"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT}
        return ActionResult(
            f"Screen size: {VIEWPORT_WIDTH}x{VIEWPORT_HEIGHT}",
            structured_content=size,
        )

    async def _send(self, command: str, params: dict[str, Any]) -> dict[str, Any]:
        response = await self._cua.command(
            command,
            params,
            timeout_sec=60,
            retry_transport=False,
        )
        if response.get("success") is False:
            raise CuaCommandError(
                str(response.get("error") or f"CUA command {command} failed")
            )
        return response

    async def _xdotool(self, *arguments: str, timeout: int = 10) -> None:
        command = "DISPLAY=:0 " + shlex.join(["/usr/bin/xdotool", *arguments])
        result = await self._cua.run_command(command, timeout_sec=timeout)
        if result.return_code != 0:
            detail = result.stderr or result.stdout or "unknown error"
            raise RuntimeError(f"xdotool failed: {detail}")

    async def _get_screen_size(self) -> tuple[int, int]:
        if self._screen_size is not None:
            return self._screen_size
        response = await self._send("get_screen_size", {})
        size = response.get("size") or response
        width, height = size.get("width"), size.get("height")
        if (
            not isinstance(width, int)
            or isinstance(width, bool)
            or not isinstance(height, int)
            or isinstance(height, bool)
            or width <= 1
            or height <= 1
        ):
            raise RuntimeError(f"invalid CUA screen size: {size!r}")
        self._screen_size = (width, height)
        return self._screen_size

    async def _to_screen(self, coordinate: list[float]) -> tuple[int, int]:
        width, height = await self._get_screen_size()
        x = min(VIEWPORT_WIDTH - 1, max(0, round(coordinate[0])))
        y = min(VIEWPORT_HEIGHT - 1, max(0, round(coordinate[1])))
        return (
            round(x * (width - 1) / (VIEWPORT_WIDTH - 1)),
            round(y * (height - 1) / (VIEWPORT_HEIGHT - 1)),
        )

    async def _to_viewport(self, x: float, y: float) -> tuple[int, int]:
        width, height = await self._get_screen_size()
        return (
            min(
                VIEWPORT_WIDTH - 1,
                max(0, round(x * (VIEWPORT_WIDTH - 1) / (width - 1))),
            ),
            min(
                VIEWPORT_HEIGHT - 1,
                max(0, round(y * (VIEWPORT_HEIGHT - 1) / (height - 1))),
            ),
        )

    @staticmethod
    def _fixed_viewport_png(data: bytes) -> bytes:
        with Image.open(io.BytesIO(data)) as source:
            image = source.convert("RGB")
            if image.size != (VIEWPORT_WIDTH, VIEWPORT_HEIGHT):
                image = image.resize(
                    (VIEWPORT_WIDTH, VIEWPORT_HEIGHT),
                    Image.Resampling.LANCZOS,
                )
            output = io.BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()

    @staticmethod
    def _only(
        arguments: dict[str, Any],
        allowed: set[str],
        *,
        required: set[str] | None = None,
    ) -> None:
        unexpected = set(arguments).difference(allowed)
        if unexpected:
            raise ValueError(f"unexpected argument(s): {', '.join(sorted(unexpected))}")
        missing = (required or set()).difference(arguments)
        if missing:
            raise ValueError(f"missing argument(s): {', '.join(sorted(missing))}")

    @classmethod
    def _coordinate(cls, value: Any, *, nonnegative: bool = True) -> list[float]:
        if not isinstance(value, list) or len(value) != 2:
            raise TypeError("coordinate must be a two-number JSON array")
        numbers = [cls._number(item, "coordinate") for item in value]
        if nonnegative and any(item < 0 for item in numbers):
            raise ValueError("coordinate values must be nonnegative")
        return numbers

    @staticmethod
    def _keys(value: Any) -> list[str]:
        if (
            not isinstance(value, list)
            or not value
            or any(not isinstance(item, str) for item in value)
        ):
            raise TypeError("keys must be a non-empty JSON array of strings")
        return value

    @staticmethod
    def _button(value: Any) -> None:
        if value not in _BUTTONS:
            raise ValueError("button must be left, right, or middle")

    @classmethod
    def _number(cls, value: Any, name: str) -> float | int:
        if not cls._is_number(value):
            raise TypeError(f"{name} must be a number")
        return value

    @staticmethod
    def _is_number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    @staticmethod
    def _normalize_keys(keys: list[str], for_xdotool: bool = True) -> list[str]:
        normalized = [_KEY_ALIASES.get(key, key.lower()) for key in keys]
        if not for_xdotool:
            return normalized
        result = []
        for key in normalized:
            lowered = key.lower()
            if (
                lowered.startswith("f")
                and lowered[1:].isdigit()
                and 1 <= int(lowered[1:]) <= 12
            ):
                result.append(lowered.upper())
            else:
                result.append(_XDOTOOL_KEYS.get(lowered, lowered))
        return result
