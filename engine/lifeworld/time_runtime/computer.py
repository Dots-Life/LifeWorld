"""Ordinary computer-server operations executed through the guest process port."""

import base64
import math


MAX_READ = 4 * 1024 * 1024
POINTER_COMMANDS = frozenset(
    {
        "get_screen_size",
        "get_cursor_position",
        "move_cursor",
        "left_click",
        "right_click",
        "double_click",
        "mouse_down",
        "mouse_up",
        "scroll_direction",
    }
)


class ComputerOperationRejected(RuntimeError):
    """An ordinary file/command rejection, with no broken desktop backend."""


class DesktopBackendError(RuntimeError):
    """The desktop backend cannot confirm the requested observation or input."""


def object_fields(value, required, optional=()):
    if (
        type(value) is not dict
        or not set(required) <= set(value)
        or set(value) - set(required) - set(optional)
    ):
        raise ValueError("invalid request fields")
    return value


def integer(value, minimum=0, maximum=(1 << 63) - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("invalid bounded integer")
    return value


def text(value):
    if type(value) is not str or "\x00" in value:
        raise ValueError("invalid computer text")
    return value


class ComputerService:
    def __init__(
        self, run_guest, capture=None, paste=None, keyboard=None, pointer=None
    ):
        self.run_guest = run_guest
        self.capture = capture
        self.paste = paste
        self.keyboard = keyboard
        self.pointer = pointer

    async def command(self, body):
        object_fields(body, ("command", "params"))
        command, params = text(body["command"]), body["params"]
        if command in {"type_text", "press_keys", "key_down", "key_up"}:
            if self.keyboard is None:
                raise DesktopBackendError("keyboard requires the local desktop session")
            if command == "type_text":
                object_fields(params, ("text",))
                self.keyboard.type(text(params["text"]))
            else:
                object_fields(params, ("keys",))
                if type(params["keys"]) is not list:
                    raise ValueError("keys must be an array")
                keys = [text(key) for key in params["keys"]]
                if command == "press_keys":
                    self.keyboard.press(keys)
                else:
                    self.keyboard.hold(keys, command == "key_down")
            return {"success": True}
        if command == "paste_text":
            object_fields(params, ("text",))
            if self.paste is None:
                raise DesktopBackendError(
                    "clipboard requires the local desktop session"
                )
            value = text(params["text"])
            try:
                await self.paste(value)
            except Exception as error:
                raise DesktopBackendError(
                    "desktop clipboard failed: " + str(error)
                ) from error
            return {"success": True}
        if command == "run_command":
            object_fields(params, ("command",), ("timeout",))
            timeout = params.get("timeout", 300)
            if (
                type(timeout) not in (int, float)
                or not math.isfinite(timeout)
                or not 0 < timeout <= 300
            ):
                raise ValueError("invalid computer command timeout")
            return await self.run_guest(
                ["/bin/bash", "-lc", text(params["command"])], timeout=timeout
            )
        if command == "xdotool":
            object_fields(params, ("args",))
            if type(params["args"]) is not list or not params["args"]:
                raise ValueError("invalid desktop input arguments")
            return await self.run_guest(
                ["/usr/bin/xdotool", *[text(arg) for arg in params["args"]]]
            )
        if command not in POINTER_COMMANDS:
            return await self.file_command(command, params)
        if self.pointer is None:
            raise DesktopBackendError("pointer requires the local desktop session")
        if command in {"get_screen_size", "get_cursor_position"}:
            object_fields(params, ())
            if command == "get_screen_size":
                return {"success": True, "size": self.pointer.size()}
            return {"success": True, "position": self.pointer.position()}
        if command == "move_cursor":
            object_fields(params, ("x", "y"))
            self.pointer.move(
                integer(params["x"], maximum=32767), integer(params["y"], maximum=32767)
            )
        elif command in {"left_click", "right_click", "double_click"}:
            object_fields(params, (), ("x", "y"))
            self.pointer_position(params)
            self.pointer.click(
                3 if command == "right_click" else 1,
                2 if command == "double_click" else 1,
            )
        elif command in {"mouse_down", "mouse_up"}:
            object_fields(params, ("button",), ("x", "y"))
            buttons = {"left": 1, "middle": 2, "right": 3}
            button = buttons.get(text(params["button"]))
            if button is None:
                raise ValueError("invalid mouse button")
            self.pointer_position(params)
            self.pointer.button(button, command == "mouse_down")
        elif command == "scroll_direction":
            object_fields(params, ("direction", "clicks"))
            buttons = {"up": 4, "down": 5, "left": 6, "right": 7}
            button = buttons.get(text(params["direction"]))
            if button is None:
                raise ValueError("invalid scroll direction")
            clicks = integer(params["clicks"], maximum=10000)
            if clicks == 0:
                return {"success": True}
            self.pointer.click(button, clicks)
        self.pointer.finish()
        return {"success": True}

    def pointer_position(self, params):
        if self.pointer is None:
            raise DesktopBackendError("pointer requires the local desktop session")
        if ("x" in params) != ("y" in params):
            raise ValueError("a cursor position requires both coordinates")
        if "x" in params:
            self.pointer.move(
                integer(params["x"], maximum=32767), integer(params["y"], maximum=32767)
            )

    @staticmethod
    def succeeded(result):
        if not result["success"] or result["return_code"] != 0:
            raise ComputerOperationRejected(
                "computer operation failed: " + result["stderr"]
            )

    async def file_command(self, command, params):
        args = []
        if command == "write_text":
            object_fields(params, ("path", "content"))
            code = "from pathlib import Path;import sys;Path(sys.argv[1]).write_text(sys.argv[2],encoding='utf-8')"
            args = [text(params["path"]), text(params["content"])]
        elif command == "read_bytes":
            object_fields(params, ("path", "offset", "length"))
            code = "import sys,base64;f=open(sys.argv[1],'rb');f.seek(int(sys.argv[2]));print(base64.b64encode(f.read(int(sys.argv[3]))).decode())"
            args = [
                text(params["path"]),
                str(integer(params["offset"])),
                str(integer(params["length"], maximum=MAX_READ)),
            ]
        elif command == "screenshot":
            object_fields(params, ())
            if self.capture is None:
                raise DesktopBackendError(
                    "screenshot requires the local desktop session"
                )
            try:
                return self.capture()
            except Exception as error:
                raise DesktopBackendError(
                    "desktop capture failed: " + str(error)
                ) from error
        else:
            raise ValueError("unsupported computer command")
        result = await self.run_guest(["/usr/bin/python3", "-c", code, *args])
        self.succeeded(result)
        if command == "read_bytes":
            encoded = result["stdout"].strip()
            try:
                base64.b64decode(encoded, validate=True)
            except ValueError as error:
                raise DesktopBackendError(
                    "desktop file reader returned invalid encoding"
                ) from error
            return {"success": True, "content_b64": encoded}
        return {"success": True}
