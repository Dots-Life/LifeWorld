"""Explicit pinned-SDK PTY regression; run with the installed guest SDK Python."""

import json
import re
import tempfile

from openhands.tools.terminal.definition import TerminalAction
from openhands.tools.terminal.terminal.subprocess_terminal import SubprocessTerminal
from openhands.tools.terminal.terminal.terminal_session import TerminalSession


def run():
    with tempfile.TemporaryDirectory(prefix="terminal-boundary-") as directory:
        term = SubprocessTerminal(directory, env={"TERM": "xterm-256color"})
        session = TerminalSession(term, no_change_timeout_seconds=1)
        session.initialize()
        records = []

        def execute(command, *, expected=None, code=0, **kwargs):
            observation = session.execute(TerminalAction(command=command, **kwargs))
            records.append(
                {
                    "command": command,
                    "observation": observation.model_dump(mode="json"),
                    "raw": term.read_screen(),
                }
            )
            assert observation.exit_code == code, records[-1]
            if expected is not None:
                clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", observation.text).strip()
                clean = clean.removeprefix(command.strip()).strip()
                assert clean == expected, records[-1]
            return observation

        try:
            execute("printf 'first\\n'\n", expected="first")
            execute(
                "sleep 0.2; printf 'upload-A\\n'; sleep 0.2; printf 'upload-B\\n'",
                expected="upload-A\nupload-B",
            )
            execute("printf 'query-C\\n'", expected="query-C")
            execute(
                "python3 -c \"\nimport time\ntime.sleep(0.2)\nprint('multiline-D')\n\"",
                expected="multiline-D",
            )
            execute("export RETAINED_VALUE=persistent; mkdir nested; cd nested")
            execute(
                'printf "%s\\n" "$RETAINED_VALUE"; basename "$PWD"',
                expected="persistent\nnested",
            )
            execute("bash -c 'printf failed; exit 7'", expected="failed", code=7)
            large = execute("python3 -c 'print(\"x\" * 40000)' ")
            assert large.text.count("x") >= 10000, (
                len(large.text),
                large.text[:120],
                large.text[-120:],
            )
            execute("sleep 60", code=-1)
            rejected = execute("printf should-not-run", code=-1)
            assert "still running" in str(rejected.to_llm_content).lower()
            execute("C-c", is_input=True, code=130)
            execute("printf 'reused\\n'", expected="reused")
        finally:
            session.close()
        print(json.dumps({"passed": True, "cases": records}, ensure_ascii=False))


if __name__ == "__main__":
    run()
