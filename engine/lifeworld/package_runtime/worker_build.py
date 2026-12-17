"""PEP 517 hooks and author tests, already inside the build jail."""

from contextlib import redirect_stdout, redirect_stderr
import importlib
import io
import json
import os
from pathlib import Path
import sys
import traceback


class Log(io.StringIO):
    def write(self, value):
        if self.tell() + len(value) > 1024 * 1024:
            raise RuntimeError("Build output exceeds one MiB")
        return super().write(value)


def execute(request):
    sys.path[:0] = ["/tools", "/work/project/python", "/work/project/src"]
    os.chdir("/work/project")
    os.environ.update(
        {
            "TMPDIR": "/work/tmp",
            "LANG": "C.UTF-8",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    log = Log()
    try:
        with redirect_stdout(log), redirect_stderr(log):
            if request["action"] == "build.wheel":
                for relative in reversed(request["backend_paths"]):
                    path = (Path.cwd() / relative).resolve()
                    if not path.is_relative_to(Path.cwd()):
                        raise ValueError("Build backend path escapes its project")
                    sys.path.insert(0, str(path))
                module, _, object_path = request["backend"].partition(":")
                backend = importlib.import_module(module)
                for name in object_path.split(".") if object_path else ():
                    backend = getattr(backend, name)
                # Dynamic requirements are resolved by the trusted downloader
                # before a second fresh hook invocation. No hook gets network.
                if request["hook"] == "requirements":
                    hook = getattr(backend, "get_requires_for_build_wheel", None)
                    value = [] if hook is None else hook(config_settings={})
                else:
                    value = backend.build_wheel("/work/wheels", config_settings={})
            elif request["action"] == "build.tests":
                os.environ["LIFEWORLD_DATASET_BINDINGS"] = json.dumps(
                    request["datasets"]
                )
                import pytest

                value = int(
                    pytest.main(
                        [
                            "-q",
                            "--capture=sys",
                            "-p",
                            "no:cacheprovider",
                            "--basetemp=/work/tmp/pytest",
                            "--log-file=/work/tmp/pytest.log",
                            "/work/project/tests",
                        ]
                    )
                )
            else:
                raise ValueError("Unknown build action")
        return {"ok": True, "value": value, "log": log.getvalue()}
    except BaseException:
        return {
            "ok": False,
            "log": log.getvalue(),
            "error": traceback.format_exc()[-16000:],
        }
