"""Execute the kernel's process-visibility predicate across caller/target roles."""

from pathlib import Path
import subprocess

import pytest


@pytest.fixture(scope="module")
def visibility(tmp_path_factory):
    root = Path(__file__).resolve().parents[1]
    patch = (
        root / "experiments/unified_time/linux-6.16-guest-control-visibility.patch"
    ).read_text()
    added = "\n".join(
        line[1:]
        for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )
    code = added[
        added.index(
            "static bool uml_tt_command_task(struct task_struct *task)\n{"
        ) : added.index("EXPORT_SYMBOL_GPL")
    ]
    # Compile the role predicates; the filesystem hook is exercised by the
    # separate real-guest probe with the same patched kernel.
    start = code.index("/* Use a full pathname buffer")
    end = code.index("bool uml_tt_task_visible", start)
    code = code[:start] + code[end:]
    work = tmp_path_factory.mktemp("proc-visibility")
    (work / "check.c").write_text(
        """
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
struct kernfs_node { const char *name; struct kernfs_node *__parent; };
struct cgroup { struct kernfs_node *kn; };
struct task_struct { int uid; struct cgroup *group; };
static struct task_struct *current;
static bool time_travel_external_cpu;
#define GLOBAL_ROOT_UID 0
#define current_euid() (current->uid)
#define task_euid(t) ((t)->uid)
#define uid_eq(a,b) ((a)==(b))
#define rcu_dereference(p) (p)
#define rcu_read_lock() ((void)0)
#define rcu_read_unlock() ((void)0)
static struct cgroup *task_dfl_cgroup(struct task_struct *t) { return t->group; }
static int kernfs_name(struct kernfs_node *n, char *buf, size_t size) {
    return snprintf(buf, size, "%s", n->name);
}
"""
        + code
        + """
int main(int argc, char **argv) {
    if (argc != 7) return 2;
    struct kernfs_node parent = {"user-1000.slice", NULL};
    struct kernfs_node caller_group = {argv[2], &parent};
    struct kernfs_node target_group = {argv[4], &parent};
    struct cgroup cg = {&caller_group}, tg = {&target_group};
    struct task_struct caller = {atoi(argv[1]), &cg}, target = {atoi(argv[3]), &tg};
    current = &caller;
    time_travel_external_cpu = atoi(argv[5]);
    printf("%d\\n", uml_tt_task_visible(atoi(argv[6]) ? current : &target));
}
"""
    )
    binary = work / "check"
    subprocess.run(
        ["cc", "-Wall", "-Wextra", "-Werror", str(work / "check.c"), "-o", str(binary)],
        check=True,
    )
    return binary


@pytest.mark.parametrize(
    "caller,target_uid,target,expected",
    [
        ("vte-spawn-1.scope", 0, "root", False),
        ("app-cron.scope", 0, "root", False),
        ("vte-spawn-1.scope", 1000, "session-2.scope", False),
        ("app-cron.scope", 1000, "session-2.scope", False),
        ("user-1000.slice", 0, "root", False),
        ("user-1000.slice", 1000, "session-2.scope", False),
        ("desktop", 1000, "session-2.scope", False),
        ("unclassified", 0, "root", False),
        ("unclassified", 1000, "session-2.scope", False),
        ("user-1000.slice", 1000, "desktop", True),
        ("desktop", 1000, "app-cron.scope", True),
        ("vte-spawn-1.scope", 1000, "vte-spawn-1.scope", True),
        ("vte-spawn-1.scope", 1000, "app-cron.scope", True),
        ("vte-spawn-1.scope", 1000, "desktop", True),
        ("session-2.scope", 1000, "vte-spawn-1.scope", True),
    ],
)
def test_agent_commands_hide_controls_but_keep_ordinary_applications(
    visibility, caller, target_uid, target, expected
):
    result = subprocess.check_output(
        [str(visibility), "1000", caller, str(target_uid), target, "1", "0"], text=True
    )
    assert result.strip() == str(int(expected))


@pytest.mark.parametrize(
    "uid,enabled,self_target", [(0, 1, 0), (1000, 0, 0), (1000, 1, 1)]
)
def test_controller_non_native_kernel_and_self_remain_accessible(
    visibility, uid, enabled, self_target
):
    assert (
        subprocess.check_output(
            [
                str(visibility),
                str(uid),
                "vte-spawn-1.scope",
                "0",
                "root",
                str(enabled),
                str(self_target),
            ],
            text=True,
        ).strip()
        == "1"
    )
