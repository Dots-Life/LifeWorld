"""Exercise the actual supervisor/worker protocol with explicit X11 doubles."""

import json
from pathlib import Path
import subprocess
import sys


SOURCE = Path(__file__).resolve().parents[1] / "lifeworld/time_runtime"


def run_desktop(tmp_path, commands):
    for name in ("computer.py", "computer_cli.py", "clipboard.py"):
        (tmp_path / name).write_text((SOURCE / name).read_text())
    marker = tmp_path / "input-effects.txt"
    (tmp_path / "keyboard.py").write_text(
        "from pathlib import Path\n"
        "class Keyboard:\n"
        " display=None\n"
        " def press(self,keys):\n"
        "  if len(keys)>8:raise ValueError('a key chord requires 1..8 keys')\n"
        f"  with Path({str(marker)!r}).open('a') as f:f.write('one partial key\\n')\n"
        "  raise RuntimeError('X11 submission failed after first transition')\n"
        " def close(self):pass\n"
    )
    (tmp_path / "pointer.py").write_text(
        "class Pointer:\n def __init__(self,display):pass\n"
        " def size(self):return {'width':1280,'height':720}\n"
    )
    (tmp_path / "screen.py").write_text(
        "class Screen:\n def __init__(self,pointer):pass\n"
        " def capture(self):raise ValueError('unsupported backend pixels')\n"
    )
    result = subprocess.run(
        [sys.executable, "-u", str(tmp_path / "computer_cli.py")],
        input="".join(json.dumps(body) + "\n" for body in commands),
        capture_output=True,
        text=True,
        timeout=15,
    )
    return result, [json.loads(line) for line in result.stdout.splitlines()], marker


def test_bad_chord_is_rejected_without_poisoning_the_desktop(tmp_path):
    result, rows, marker = run_desktop(
        tmp_path,
        [
            {"command": "press_keys", "params": {"keys": ["a"] * 9}},
            {"command": "get_screen_size", "params": {}},
        ],
    )
    assert result.returncode == 0, result.stderr
    assert rows[0]["success"] is False and not rows[0].get("fatal", False)
    assert rows[1]["success"] is True
    assert not marker.exists()


def test_partial_keyboard_backend_failure_is_fatal_and_never_replayed(tmp_path):
    command = {"command": "press_keys", "params": {"keys": ["a"]}}
    result, rows, marker = run_desktop(tmp_path, [command, command])
    assert result.returncode == 1
    assert len(rows) == 1
    assert rows[0]["fatal"] is True
    assert rows[0]["code"] == "desktop_backend_failed"
    assert rows[0]["effect_unknown"] is True
    assert rows[0]["command"] == "press_keys"
    assert marker.read_text() == "one partial key\n"


def test_capture_backend_value_error_is_not_misreported_as_bad_user_input(tmp_path):
    result, rows, _ = run_desktop(
        tmp_path,
        [
            {"command": "screenshot", "params": {}},
            {"command": "get_screen_size", "params": {}},
        ],
    )
    assert result.returncode == 1
    assert len(rows) == 1
    assert rows[0]["code"] == "desktop_backend_failed"
    assert rows[0]["fatal"] is True and rows[0]["effect_unknown"] is False
    assert "backend pixels" in rows[0]["error"]


def test_missing_user_file_remains_an_ordinary_rejection(tmp_path):
    result, rows, _ = run_desktop(
        tmp_path,
        [
            {
                "command": "read_bytes",
                "params": {"path": str(tmp_path / "absent"), "offset": 0, "length": 10},
            },
            {"command": "get_screen_size", "params": {}},
        ],
    )
    assert result.returncode == 0, result.stderr
    assert rows[0]["success"] is False and not rows[0].get("fatal", False)
    assert rows[1]["success"] is True
