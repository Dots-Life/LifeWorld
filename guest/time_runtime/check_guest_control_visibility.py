"""Verify that the selected UML kernel installs the guest control boundary."""

import argparse
from pathlib import Path
import re


def body(source, name):
    declaration = re.search(r"\b" + name + r"\([^;{}]*\)\n\{", source)
    assert declaration is not None, name
    return source[declaration.end() : source.index("\n}", declaration.end())]


def check(root):
    proc = (root / "fs/proc/base.c").read_text()
    source = (root / "arch/um/kernel/time.c").read_text()
    header = (root / "include/linux/um_time_source.h").read_text()
    for name in ("has_pid_permissions", "proc_pid_lookup"):
        assert "uml_tt_task_visible(task)" in body(proc, name), name
    assert "bool uml_tt_task_visible(struct task_struct *task)" in header
    assert "EXPORT_SYMBOL_GPL(uml_tt_task_visible)" in source
    assert "uml_tt_command_task(current)" in body(source, "uml_tt_task_visible")
    paths = body(source, "uml_tt_work_dentry_blocked")
    runtime_paths = body(source, "uml_tt_runtime_dentry_blocked")
    assert '"/usr/local/lib/desktop-helpers/clients"' in runtime_paths
    assert "PATH_MAX" in runtime_paths and "__putname(path)" in runtime_paths
    assert "uml_tt_command_task(current)" in paths
    assert paths.index("uml_tt_command_task(current)") < paths.index(
        "!uml_tt_shell_cgroup()"
    )
    callers = body(source, "uml_tt_command_task")
    assert "bool command = true" in callers
    assert 'command = strcmp(name, "session-2.scope") != 0' in callers
    print("guest control process and client implementation boundaries are installed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    check(parser.parse_args().root)
