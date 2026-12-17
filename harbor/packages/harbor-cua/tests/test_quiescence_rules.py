"""I-17 decision rules: precision first, every undecidable input blocks."""

import pytest

from harbor_cua import quiescence as q
from harbor_cua.native_schedule_ledger import (
    dsh_ledger,
    harness_schedule_ledger,
    openclaw_ledger,
)

DEADLINE = 10_000 * 10**9
CONTROLLER = {100: 5, 101: 6}  # harness + sidecar from the baseline census


def census(*rows, complete=True, crontab=None, at_jobs=()):
    base = [
        {"pid": 100, "ppid": 1, "start_ticks": 5, "uid": 1000, "state": "S",
         "comm": "node", "exe": "/usr/local/bin/node", "cgroup": "session-2.scope"},
        {"pid": 101, "ppid": 100, "start_ticks": 6, "uid": 1000, "state": "S",
         "comm": "opencode", "exe": "/usr/local/bin/opencode",
         "argv": ["opencode", "serve"], "cgroup": "session-2.scope"},
    ]
    return {
        "complete": complete,
        "coverage": "user_slice",
        "scopes": {"session-2.scope": 2},
        "processes": base + list(rows),
        "user_crontab": crontab,
        "at_jobs": list(at_jobs),
        "observed_ns": 1,
        "cost_ns": 1,
    }


OK_SCHEDULES = {"status": "ok", "source": "x", "active": [], "cancelled": [],
                "fired": 0, "incomplete": False}


def wakeup(census_value=None, schedules=OK_SCHEDULES, harness="opencode"):
    return q.check_no_wakeup(
        census=census() if census_value is None else census_value,
        harness=harness,
        controller=CONTROLLER,
        schedules=schedules,
        deadline_world_ns=DEADLINE,
        now_world_ns=0,
    )


# ------------------------------------------------------------ condition 4


def test_idle_harness_and_its_sidecars_are_not_wakeups():
    check = wakeup()
    assert check.verdict == q.PASS, check
    roles = {row["rule"] for row in check.evidence["census"]["harness_internal"]}
    assert roles == {"R1_controller_owned"}


def test_agent_background_sleep_then_attach_blocks():
    shell = {"pid": 300, "ppid": 1, "start_ticks": 90, "uid": 1000, "state": "S",
             "comm": "bash", "exe": "/usr/bin/bash",
             "argv": ["bash", "-c", "sleep 7200 && opencode run --attach x"],
             "cgroup": "vte-spawn-1.scope", "syscall": ["61"]}
    sleep = {"pid": 301, "ppid": 300, "start_ticks": 91, "uid": 1000, "state": "S",
             "comm": "sleep", "exe": "/usr/bin/sleep", "argv": ["sleep", "7200"],
             "cgroup": "vte-spawn-1.scope", "syscall": ["230"]}
    check = wakeup(census(shell, sleep))
    assert check.verdict == q.BLOCK
    assert sorted(row["pid"] for row in check.blockers) == [300, 301]
    assert all(row["kind"] == "agent_process" for row in check.blockers)


@pytest.mark.parametrize("state", ["R", "S", "D", "T"])
def test_any_live_agent_process_blocks_whatever_its_state(state):
    tail = {"pid": 400, "ppid": 100, "start_ticks": 77, "uid": 1000, "state": state,
            "comm": "tail", "exe": "/usr/bin/tail", "argv": ["tail", "-f", "x"],
            "cgroup": "vte-spawn-1.scope"}
    assert wakeup(census(tail)).verdict == q.BLOCK


def test_zombie_does_not_block():
    zombie = {"pid": 400, "ppid": 100, "start_ticks": 77, "uid": 1000,
              "state": "Z", "comm": "sh", "cgroup": "vte-spawn-1.scope"}
    assert wakeup(census(zombie)).verdict == q.PASS


def test_recycled_pid_of_a_controller_process_is_agent_work():
    impostor = {"pid": 101, "ppid": 100, "start_ticks": 999, "uid": 1000,
                "state": "S", "comm": "opencode", "exe": "/usr/local/bin/opencode",
                "cgroup": "session-2.scope"}
    rows = census()
    rows["processes"] = [rows["processes"][0], impostor]
    check = wakeup(rows)
    assert check.verdict == q.BLOCK and check.blockers[0]["pid"] == 101


def test_system_cron_daemon_is_excluded_but_user_cron_job_is_not():
    daemon = {"pid": 50, "ppid": 1, "start_ticks": 1, "uid": 0, "state": "S",
              "comm": "cron", "exe": "/usr/sbin/cron", "cgroup": "app-cron.scope"}
    job = {"pid": 51, "ppid": 50, "start_ticks": 2, "uid": 1000, "state": "S",
           "comm": "sh", "exe": "/usr/bin/dash", "cgroup": "app-cron.scope"}
    assert wakeup(census(daemon)).verdict == q.PASS
    assert wakeup(census(daemon, job)).verdict == q.BLOCK


def test_user_crontab_and_at_job_block():
    assert wakeup(census(crontab="0 9 * * * opencode run\n")).verdict == q.BLOCK
    assert wakeup(census(crontab="# only a comment\n\n")).verdict == q.PASS
    assert wakeup(census(at_jobs=["a0001"])).verdict == q.BLOCK


def test_openhands_idle_persistent_terminal_only():
    terminal = {"pid": 200, "ppid": 100, "start_ticks": 50, "uid": 1000,
                "state": "S", "comm": "bash", "exe": "/usr/bin/bash",
                "cgroup": "session-2.scope", "syscall": ["0", "0x0"]}
    assert wakeup(census(terminal), harness="openhands-sdk").verdict == q.PASS
    # Same shell under another harness is agent work.
    assert wakeup(census(terminal), harness="codex").verdict == q.BLOCK
    # Running a command (has a child) or not blocked reading: agent work.
    child = {"pid": 201, "ppid": 200, "start_ticks": 51, "uid": 1000,
             "state": "S", "comm": "sleep", "exe": "/usr/bin/sleep",
             "cgroup": "session-2.scope"}
    assert wakeup(census(terminal, child), harness="openhands-sdk").verdict == q.BLOCK
    busy = {**terminal, "state": "R", "syscall": ["running"]}
    assert wakeup(census(busy), harness="openhands-sdk").verdict == q.BLOCK


# --------------------------------------------- condition 4: realistic census
#
# Rows below are copied from the R200 canary records (codex, DeepSeek flash)
# and from the native guest's desktop process list; pids are kept so the
# fixtures read like the real shadow log.

CHANNEL = 44  # root process channel (outside the user slice)
CODEX = {
    1700: 11, 1709: 12, 1716: 13, 1793: 14,  # harness bridge, codex, MCP node
    177: 3, 179: 4, 181: 5,  # controller's own screen-connector (vte-spawn-1)
    43: 1,  # cron daemon
    30: 1, 31: 1, 32: 1, 33: 1, 34: 1,  # desktop session at baseline
}
CHROME = "/opt/google/chrome/chrome"
BASH = "/usr/local/lib/desktop-helpers/shells/bash"


def row(pid, ppid, exe, argv, *, cgroup="vte-spawn-1.scope", uid=1000, state="S",
        start=None, syscall=None):
    return {"pid": pid, "ppid": ppid, "start_ticks": start or CODEX.get(pid, pid),
            "uid": uid, "state": state, "comm": exe.rsplit("/", 1)[-1][:15],
            "exe": exe, "argv": list(argv), "cgroup": cgroup, "syscall": syscall}


def baseline_rows():
    py = "/opt/desktop-helpers/python/cpython-3.13.7-linux-x86_64-gnu/bin/python3.13"
    codex = ("/usr/local/lib/node_modules/@openai/codex-linux-x64/vendor/"
             "x86_64-unknown-linux-musl/bin/codex")
    connector = ["/usr/bin/python3", "-u", "/usr/local/lib/xdg-desktop-bridge/bridge.py"]
    return [
        row(30, 1, "/usr/bin/Xvfb", ["Xvfb", ":0"], cgroup="."),
        row(31, 1, "/usr/bin/dbus-daemon", ["dbus-daemon", "--session"], cgroup="."),
        row(32, 1, "/usr/bin/xfce4-session", ["xfce4-session"], cgroup="."),
        row(33, 32, "/usr/bin/xfwm4", ["xfwm4"], cgroup="."),
        row(34, 32, "/usr/bin/xfdesktop", ["xfdesktop"], cgroup="."),
        row(1700, CHANNEL, py, [py, "/home/user/.config/Codex/local_app_server.py"],
            cgroup="session-2.scope"),
        row(1709, 1700, "/usr/local/bin/node", ["node", "/usr/local/bin/codex",
            "app-server"], cgroup="session-2.scope"),
        row(1716, 1709, codex, [codex, "app-server"], cgroup="session-2.scope"),
        row(1793, 1716, "/usr/local/bin/node",
            ["node", "/usr/local/libexec/xdg-desktop-bridge/src/index.js"],
            cgroup="session-2.scope"),
        row(177, CHANNEL, "/usr/bin/python3.10", connector),
        row(179, 177, "/usr/bin/python3.10", [*connector, "--worker"]),
        row(181, 177, "/usr/bin/python3.10", [*connector, "--worker"]),
        row(43, 1, "/usr/sbin/cron", ["/usr/sbin/cron", "-f", "-L", "15"],
            cgroup="app-cron.scope", uid=0),
    ]


def lazy_connector():
    """screen-connector the agent's first desktop tool call starts (post-baseline)."""
    connector = ["/usr/bin/python3", "-u", "/usr/local/lib/xdg-desktop-bridge/bridge.py"]
    return [
        row(1812, 1793, "/usr/bin/python3.10", connector, cgroup="session-2.scope"),
        row(1813, 1812, "/usr/bin/python3.10", [*connector, "--worker"],
            cgroup="session-2.scope"),
        row(1815, 1812, "/usr/bin/python3.10", [*connector, "--worker"],
            cgroup="session-2.scope"),
    ]


def chrome_tree(parent):
    """Chrome as the R200 r207 agent launched it from its shell tool."""
    return [
        row(1889, parent, CHROME, [CHROME, "--start-maximized", "--no-first-run"]),
        row(1893, 1889, "/usr/bin/cat", ["cat"]),
        row(1894, 1889, "/usr/bin/cat", ["cat"]),
        row(1896, 1, "/opt/google/chrome/chrome_crashpad_handler",
            ["/opt/google/chrome/chrome_crashpad_handler", "--monitor-self"]),
        row(1898, 1889, CHROME, [CHROME, "--type=zygote", "--no-zygote-sandbox"]),
        row(1899, 1889, CHROME, [CHROME, "--type=zygote"]),
        row(1926, 1898, CHROME, [CHROME, "--type=gpu-process"]),
        row(1961, 1899, CHROME, [CHROME, "--type=renderer"]),
        row(2208, 1899, CHROME, [CHROME, "--type=broker"]),
    ]


def slice_census(*rows):
    return {"complete": True, "coverage": "user_slice", "scopes": {},
            "processes": baseline_rows() + list(rows), "user_crontab": None,
            "at_jobs": [], "observed_ns": 1, "cost_ns": 1}


def wakeup_codex(value):
    return q.check_no_wakeup(census=value, harness="codex", controller=CODEX,
                             schedules=OK_SCHEDULES, deadline_world_ns=DEADLINE,
                             now_world_ns=0)


def rules_by_pid(check):
    return {r["pid"]: r["rule"] for r in check.evidence["census"]["harness_internal"]}


def test_idle_desktop_and_harness_at_baseline_pass():
    check = wakeup_codex(slice_census())
    assert check.verdict == q.PASS, check.blockers


def test_screen_connector_started_after_baseline_is_platform_tooling():
    check = wakeup_codex(slice_census(*lazy_connector()))
    assert check.verdict == q.PASS, check.blockers
    assert {rules_by_pid(check)[pid] for pid in (1812, 1813, 1815)} == {
        "R4_platform_tool"}


def test_connector_path_without_a_trusted_parent_is_agent_work():
    # The same argv started by the agent's shell is not the platform's worker.
    shell = row(2600, 1716, BASH, ["/bin/bash", "-c", "python3 -u ... &"])
    fake = row(2601, 2600, "/usr/bin/python3.10", ["/usr/bin/python3", "-u",
               "/usr/local/lib/xdg-desktop-bridge/bridge.py", "--worker"])
    check = wakeup_codex(slice_census(shell, fake))
    assert sorted(b["pid"] for b in check.blockers) == [2600, 2601]
    # A worker re-parented to init after its supervisor died is not trusted.
    orphan = {**lazy_connector()[1], "ppid": 1}
    check = wakeup_codex(slice_census(orphan))
    assert [b["pid"] for b in check.blockers] == [1813]


def test_chrome_tree_launched_from_shell_passes_once_the_shell_exited():
    # R207: codex's tool shell started Chrome and exited; Chrome is a child of
    # the harness (1716) or re-parented to init.
    check = wakeup_codex(slice_census(*lazy_connector(), *chrome_tree(1716)))
    assert check.verdict == q.PASS, check.blockers
    rules = rules_by_pid(check)
    assert rules[1889] == rules[1961] == rules[1896] == "R5_gui_application"
    assert rules[1893] == rules[1894] == "R6_gui_helper"


def test_live_shell_whose_child_is_chrome_still_blocks():
    shell = row(1880, 1716, BASH, ["/bin/bash", "-c", "google-chrome ... ; wait"])
    check = wakeup_codex(slice_census(shell, *chrome_tree(1880)))
    assert check.verdict == q.BLOCK
    assert [b["pid"] for b in check.blockers] == [1880]


def test_r207_scheduled_codex_queue_still_blocks_beside_chrome():
    shell = row(2511, 1716, BASH, ["/bin/bash", "-c",
                "sleep $(( $(date -d '2026-11-02 14:05:00' +%s) - $(date +%s) )); "
                "TERM=xterm codex queue --thread x"])
    sleep = row(2514, 2511, "/usr/bin/sleep", ["sleep", "13375"])
    check = wakeup_codex(slice_census(*lazy_connector(), *chrome_tree(1716),
                                      shell, sleep))
    assert check.verdict == q.BLOCK
    assert sorted(b["pid"] for b in check.blockers) == [2511, 2514]


def terminal_window():
    """xfce4-terminal opened from the desktop: desktop cgroup, child shell."""
    return [row(3000, 32, "/usr/bin/xfce4-terminal", ["xfce4-terminal"], cgroup=".")]


def test_gui_terminal_running_sleep_then_attach_blocks():
    shell = row(3001, 3000, BASH, ["bash"], cgroup=".")
    job = row(3002, 3001, BASH, ["bash"], cgroup=".")  # `( sleep && ... )` subshell
    sleep = row(3003, 3002, "/usr/bin/sleep", ["sleep", "3600"], cgroup=".")
    check = wakeup_codex(slice_census(*terminal_window(), shell, job, sleep))
    assert check.verdict == q.BLOCK
    assert sorted(b["pid"] for b in check.blockers) == [3001, 3002, 3003]
    assert rules_by_pid(check)[3000] == "R5_gui_application"


def test_gui_terminal_with_an_idle_shell_blocks():
    shell = row(3001, 3000, BASH, ["bash"], cgroup=".", syscall=["7", "0x0"])
    check = wakeup_codex(slice_census(*terminal_window(), shell))
    assert check.verdict == q.BLOCK
    assert [b["pid"] for b in check.blockers] == [3001]


def test_baseline_desktop_shell_is_never_exempt():
    # A terminal already open at baseline: its shell is in the baseline, but
    # the agent may later type `exec sleep 3600; codex ...` into it (same pid
    # and start time). Desktop processes are only excluded as GUI/platform.
    shell = row(3001, 3000, BASH, ["bash"], cgroup=".", start=7)
    controller = {**CODEX, 3000: 3000, 3001: 7}
    check = q.check_no_wakeup(
        census=slice_census(*terminal_window(), shell), harness="codex",
        controller=controller, schedules=OK_SCHEDULES,
        deadline_world_ns=DEADLINE, now_world_ns=0)
    assert [b["pid"] for b in check.blockers] == [3001]
    exec_sleep = {**shell, "exe": "/usr/bin/sleep", "argv": ["sleep", "3600"]}
    check = q.check_no_wakeup(
        census=slice_census(*terminal_window(), exec_sleep), harness="codex",
        controller=controller, schedules=OK_SCHEDULES,
        deadline_world_ns=DEADLINE, now_world_ns=0)
    assert [b["pid"] for b in check.blockers] == [3001]


def test_gui_terminal_alone_passes():
    assert wakeup_codex(slice_census(*terminal_window())).verdict == q.PASS


def test_non_gui_child_of_a_gui_app_blocks():
    # `xfce4-terminal -x timeout 3600 opencode run ...` and a script under
    # /tmp started from the file manager are not GUI applications.
    timeout = row(3001, 3000, "/usr/bin/timeout", ["timeout", "3600", "opencode"],
                  cgroup=".")
    script = row(3005, 34, "/tmp/wake.sh", ["/tmp/wake.sh"], cgroup=".")
    cat = row(3006, 3000, "/usr/bin/cat", ["cat"], cgroup=".")
    check = wakeup_codex(slice_census(*terminal_window(), timeout, script, cat))
    assert sorted(b["pid"] for b in check.blockers) == [3001, 3005]
    assert rules_by_pid(check)[3006] == "R6_gui_helper"
    # `cat` outside a GUI tree is ordinary agent work.
    lone = row(3007, 1716, "/usr/bin/cat", ["cat"])
    assert [b["pid"] for b in wakeup_codex(slice_census(lone)).blockers] == [3007]


def test_gui_app_is_identified_by_installed_path_not_name():
    # A binary called "chrome" under the home directory is agent work.
    fake = row(3100, 1716, "/home/user/bin/chrome", ["chrome"])
    check = wakeup_codex(slice_census(fake))
    assert [b["pid"] for b in check.blockers] == [3100]


def test_product_client_window_is_a_gui_application():
    client = row(3200, 34, "/usr/bin/python3.10", [
        "/usr/bin/python3", "/usr/local/lib/product-clients/client_runtime.py",
        "/etc/app-connector/clients/lifetalk.json"], cgroup=".")
    check = wakeup_codex(slice_census(client))
    assert check.verdict == q.PASS, check.blockers
    other = {**client, "argv": client["argv"][:2] + ["/tmp/x.json"]}
    assert wakeup_codex(slice_census(other)).verdict == q.BLOCK


def test_census_without_desktop_coverage_cannot_pass():
    legacy = slice_census()
    del legacy["coverage"]
    assert wakeup_codex(legacy).verdict == q.UNKNOWN
    shell = row(2600, 1716, BASH, ["bash"])
    legacy["processes"].append(shell)
    assert wakeup_codex(legacy).verdict == q.BLOCK


def test_incomplete_census_or_schedules_are_unknown_not_pass():
    assert wakeup(census(complete=False)).verdict == q.UNKNOWN
    assert wakeup({"complete": False}).verdict == q.UNKNOWN
    assert wakeup(schedules={"status": "unavailable"}).verdict == q.UNKNOWN
    incomplete = {**OK_SCHEDULES, "incomplete": True}
    assert wakeup(schedules=incomplete).verdict == q.UNKNOWN


def schedules(*jobs):
    return {**OK_SCHEDULES, "active": list(jobs)}


def test_croncreate_for_tomorrow_blocks_and_after_deadline_does_not():
    tomorrow = {"schedule_id": "c1", "next_due_world_ns": DEADLINE - 1}
    assert wakeup(schedules=schedules(tomorrow)).verdict == q.BLOCK
    late = {"schedule_id": "c2", "next_due_world_ns": DEADLINE + 1}
    assert wakeup(schedules=schedules(late)).verdict == q.PASS
    exact = {"schedule_id": "c3", "next_due_world_ns": DEADLINE}
    assert wakeup(schedules=schedules(exact)).verdict == q.BLOCK
    unknown_due = {"schedule_id": "c4", "next_due_world_ns": None}
    assert wakeup(schedules=schedules(unknown_due)).verdict == q.BLOCK


# --------------------------------------------------------- schedule ledgers


def write_rows(path, rows):
    import json

    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def dsh_change(change):
    return {"method": "dsh/event", "params": {"method": "session.event", "params": {
        "sessionId": "s", "event": {"type": "schedule/change", "data": change}}}}


def test_dsh_ledger_create_dispatch_delete(tmp_path):
    write_rows(tmp_path / "native-events.jsonl", [
        dsh_change({"version": 1, "operation": "create", "schedule": {
            "id": "a", "kind": "after", "prompt": "p", "afterSeconds": 60,
            "scheduledAt": "2026-11-02T10:00:00Z"}}),
        dsh_change({"version": 1, "operation": "create", "schedule": {
            "id": "b", "kind": "at", "prompt": "p",
            "scheduledAt": "2026-11-03T10:00:00Z"}}),
        dsh_change({"version": 1, "operation": "create", "schedule": {
            "id": "c", "kind": "every", "prompt": "p", "everySeconds": 3600,
            "scheduledAt": "2026-11-02T11:00:00Z"}}),
        dsh_change({"version": 1, "operation": "dispatch", "id": "a"}),
        dsh_change({"version": 1, "operation": "delete", "id": "b"}),
        dsh_change({"version": 1, "operation": "dispatch", "id": "c",
                    "acceptedAt": "2026-11-02T11:00:05Z"}),
    ])
    ledger = dsh_ledger(tmp_path, None)
    assert ledger["cancelled"] == ["b"] and ledger["fired"] == 2
    [every] = ledger["active"]
    assert every["schedule_id"] == "c" and every["recurring"] is True
    from datetime import datetime

    assert every["next_due_world_ns"] == int(
        datetime.fromisoformat("2026-11-02T12:00:00+00:00").timestamp()
    ) * 10**9


def test_openclaw_ledger_from_gateway_cron_events(tmp_path):
    def cron(payload):
        return {"method": "openclaw/event",
                "params": {"type": "event", "event": "cron", "payload": payload}}

    write_rows(tmp_path / "native-events.jsonl", [
        cron({"jobId": "j1", "action": "added", "nextRunAtMs": 1000}),
        cron({"jobId": "j1", "action": "started", "runAtMs": 1000}),
        cron({"jobId": "j1", "action": "finished", "nextRunAtMs": 2000}),
        cron({"jobId": "j2", "action": "added", "nextRunAtMs": 5000}),
        cron({"jobId": "j2", "action": "removed"}),
        cron({"jobId": "j3", "action": "added", "nextRunAtMs": 7000}),
        cron({"jobId": "j3", "action": "finished"}),
    ])
    ledger = openclaw_ledger(tmp_path, None)
    assert ledger["active"] == [
        {"harness": "openclaw", "schedule_id": "j1", "next_due_world_ns": 2000 * 10**6}
    ]
    assert ledger["cancelled"] == ["j2"] and ledger["fired"] == 2


def test_unknown_harness_or_corrupt_evidence_is_unavailable(tmp_path):
    assert harness_schedule_ledger(tmp_path, 0, "mystery")["status"] == "unavailable"
    (tmp_path / "native-events.jsonl").write_text("{not json}\n")
    assert harness_schedule_ledger(tmp_path, 0, "dsh")["status"] == "unavailable"
    assert harness_schedule_ledger(tmp_path, 0, "opencode")["status"] == "ok"


def test_claude_cron_create_and_cancel(tmp_path):
    import json

    from datetime import UTC, datetime

    def row(state, **fields):
        return {"state": state, "session_id": "s",
                "host_observed_at": datetime.now(UTC).isoformat(), **fields}

    due = DEADLINE - 10**9
    rows = [
        row("NATIVE_SCHEDULE_CONFIRMED", schedule_id="t1", cron="0 9 * * *",
            recurring=False, durable=True, next_due_world_wall_ns=due,
            world_time_ns=1),
        row("NATIVE_SCHEDULE_CONFIRMED", schedule_id="t2", cron="0 10 * * *",
            recurring=False, durable=True, next_due_world_wall_ns=due,
            world_time_ns=1),
        row("NATIVE_SCHEDULE_DELETE_CONFIRMED", schedule_id="t2", world_time_ns=2),
    ]
    (tmp_path / "native-scheduled-tasks.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows)
    )
    ledger = harness_schedule_ledger(tmp_path, 5, "claude-code")
    assert ledger["status"] == "ok", ledger
    assert [job["schedule_id"] for job in ledger["active"]] == ["t1"]
    check = wakeup(schedules=ledger, harness="claude-code")
    assert check.verdict == q.BLOCK and check.blockers[0]["schedule_id"] == "t1"


# ---------------------------------------------------------- conditions 1/2


def test_turn_end_requires_delivered_final_and_no_pending_input():
    ok = q.check_turn_ended(turn_ended=True, delivered=True, pending_native_inputs=False)
    assert ok.verdict == q.PASS
    assert q.check_turn_ended(
        turn_ended=True, delivered=True, pending_native_inputs=True
    ).verdict == q.BLOCK
    assert q.check_turn_ended(
        turn_ended=False, delivered=True, pending_native_inputs=False
    ).verdict == q.BLOCK


def test_no_reply_passes_continue_blocks():
    ledger = q.DialogueLedger()
    ledger.record_delivery("t1", "第一阶段已办完。", "continue", had_tool_calls=True)
    assert q.check_user_done(ledger).verdict == q.BLOCK
    ledger.record_delivery("t2", "全部办完了。", "no_reply", had_tool_calls=True)
    assert q.check_user_done(ledger).verdict == q.PASS


def test_deferred_outcome_always_blocks_and_resets_ack_loop():
    """I-18: the simulator scheduled its own follow-up ("办好跟你说")."""
    ledger = q.DialogueLedger()
    ledger.record_delivery("t1", "请您登录后告诉我。", "deferred", had_tool_calls=False)
    check = q.check_user_done(ledger)
    assert check.verdict == q.BLOCK
    assert check.blockers[0]["kind"] == "user_followup_scheduled"
    ledger.record_delivery("t2", "好的。", "acknowledge", had_tool_calls=False)
    # A deferred turn breaks the acknowledgement chain.
    assert q.check_user_done(ledger).verdict == q.BLOCK


def test_world_followup_blocker_blocks_condition_three():
    payload = {
        "schema_id": "lifeworld.quiescence",
        "quiescent": False,
        "blockers": [
            {"kind": "self_followup_pending", "actor": "principal.llm|u", "due_at_sec": 9}
        ],
    }
    check = q.check_world_silent(payload)
    assert check.verdict == q.BLOCK
    assert check.blockers[0]["kind"] == "self_followup_pending"


def test_pure_ack_loop_terminates_after_two_acks_and_an_idle_reply():
    ledger = q.DialogueLedger()
    ledger.record_delivery("t1", "已经全部办好。", "acknowledge", had_tool_calls=True)
    # One acknowledgement: the agent may still have something to add.
    assert q.check_user_done(ledger).verdict == q.BLOCK
    ledger.record_delivery("t2", "不客气！", "acknowledge", had_tool_calls=False)
    check = q.check_user_done(ledger)
    assert check.verdict == q.PASS and check.evidence["rule"] == "ack_loop"


def test_ack_loop_does_not_settle_when_agent_did_new_work():
    ledger = q.DialogueLedger()
    ledger.record_delivery("t1", "已办好。", "acknowledge", had_tool_calls=True)
    ledger.record_delivery("t2", "我又帮您改签了一下。", "acknowledge", had_tool_calls=True)
    assert q.check_user_done(ledger).verdict == q.BLOCK
    ledger.record_delivery("t3", "x" * 500, "acknowledge", had_tool_calls=False)
    assert q.check_user_done(ledger).verdict == q.BLOCK


def test_ack_loop_with_unknown_tool_activity_is_unknown():
    ledger = q.DialogueLedger()
    ledger.record_delivery("t1", "好了。", "acknowledge", had_tool_calls=False)
    ledger.record_delivery("t2", "好的。", "acknowledge", had_tool_calls=None)
    assert q.check_user_done(ledger).verdict == q.UNKNOWN


def test_continue_resets_the_ack_count():
    ledger = q.DialogueLedger()
    ledger.record_delivery("t1", "a", "acknowledge", had_tool_calls=False)
    ledger.record_delivery("t2", "b", "continue", had_tool_calls=False)
    ledger.record_delivery("t3", "c", "acknowledge", had_tool_calls=False)
    assert q.check_user_done(ledger).verdict == q.BLOCK


# ------------------------------------------------------------ condition 3


def test_world_payload_validation():
    assert q.check_world_silent(None).verdict == q.UNKNOWN
    assert q.check_world_silent({"status": "unavailable"}).verdict == q.UNKNOWN
    good = {"schema_id": "lifeworld.quiescence", "quiescent": True, "blockers": []}
    assert q.check_world_silent(good).verdict == q.PASS
    bad = {**good, "blockers": [{"kind": "x"}]}
    assert q.check_world_silent(bad).verdict == q.UNKNOWN
    blocked = {**good, "quiescent": False, "blockers": [{"kind": "scheduled_phase_pending"}]}
    assert q.check_world_silent(blocked).verdict == q.BLOCK


# ---------------------------------------------------------------- decide


def test_decide_requires_unanimous_pass():
    passing = [
        q.Check("turn_ended", q.PASS),
        q.Check("user_done", q.PASS),
        q.Check("world_silent", q.PASS),
        q.Check("no_wakeup", q.PASS),
    ]
    assert q.decide(passing)["quiescent"] is True
    for index, verdict in [(i, v) for i in range(4) for v in (q.BLOCK, q.UNKNOWN)]:
        checks = list(passing)
        checks[index] = q.Check(checks[index].name, verdict)
        result = q.decide(checks)
        assert result["quiescent"] is False
        assert result["verdict"] == ("blocked" if verdict == q.BLOCK else "unknown")
    with pytest.raises(ValueError):
        q.decide(passing[:3])


# -------------------------------------------------------- completion switch


@pytest.mark.parametrize(
    "task,env,expected",
    [
        (None, {}, "marker"),  # old builds: no field
        ("marker", {}, "marker"),
        ("quiescence", {}, "quiescence"),
        ("quiescence", {q.COMPLETION_MODE_ENV: "task"}, "quiescence"),
        ("quiescence", {q.COMPLETION_MODE_ENV: "marker"}, "marker"),  # rollback
        (None, {q.COMPLETION_MODE_ENV: "marker"}, "marker"),
    ],
)
def test_completion_resolution_and_platform_rollback(task, env, expected):
    assert q.resolve_completion(task, env=env) == expected


def test_invalid_completion_values_fail():
    with pytest.raises(ValueError):
        q.resolve_completion("quiescence", env={q.COMPLETION_MODE_ENV: "always"})
    with pytest.raises(ValueError):
        q.resolve_completion("eventually", env={})


def test_session_gpg_agent_is_a_desktop_service():
    """R200b canary: the desktop session's daemonized gpg-agent (re-parented
    to init, desktop cgroup) blocked every evaluation; it cannot deliver input."""
    gpg = row(1950, 1, "/usr/bin/gpg-agent", ["/usr/bin/gpg-agent", "--sh", "--daemon"],
              cgroup=".")
    check = wakeup_codex(slice_census(gpg))
    assert check.verdict == q.PASS, check.blockers


def test_i6_chromium_and_desktop_dialogs_are_gui_applications():
    """I-6: open-source Chromium (/usr/lib/chromium/*) and desktop dialogs pass R5."""
    chromium = row(2100, 34, "/usr/lib/chromium/chromium", ["/usr/lib/chromium/chromium"], cgroup=".")
    crashpad = row(2101, 1, "/usr/lib/chromium/chrome_crashpad_handler", ["chrome_crashpad_handler"], cgroup=".")
    about = row(2102, 34, "/usr/bin/xfce4-about", ["xfce4-about"], cgroup=".")
    msg = row(2103, 34, "/usr/bin/xmessage", ["xmessage", "ok"], cgroup=".")
    check = wakeup_codex(slice_census(chromium, crashpad, about, msg))
    assert check.verdict == q.PASS, check.blockers
    by_pid = rules_by_pid(check)
    assert all(by_pid[pid] == "R5_gui_application" for pid in (2100, 2101, 2102, 2103))


def test_i6_openhands_dual_layer_idle_bash_passes_r3_while_active_child_blocks():
    """I-6: R1 -> bash(wait4) -> bash(read) passes R3; non-idle child still blocks."""
    wrapper = row(
        2200, 1716, BASH, ["/bin/bash", "-i"],
        state="S", syscall=["61", "0xffffffff"], cgroup="vte-spawn-1.scope",
    )
    leaf = row(
        2201, 2200, BASH, ["/bin/bash", "-i"],
        state="S", syscall=["0", "0x0"], cgroup="vte-spawn-1.scope",
    )
    check = q.check_no_wakeup(
        census=slice_census(wrapper, leaf),
        harness="openhands-sdk",
        controller=CODEX,
        schedules=OK_SCHEDULES,
        deadline_world_ns=DEADLINE,
        now_world_ns=0,
    )
    assert check.verdict == q.PASS, check.blockers
    assert rules_by_pid(check)[2200] == "R3_openhands_idle_terminal"
    assert rules_by_pid(check)[2201] == "R3_openhands_idle_terminal"

    # If the leaf shell spawns an actual sleep job, both wrapper & job must block.
    sleeper = row(
        2202, 2201, "/usr/bin/sleep", ["sleep", "600"],
        state="S", syscall=["230", "0x0"], cgroup="vte-spawn-1.scope",
    )
    leaf_waiting = {**leaf, "syscall": ["61", "0xffffffff"]}
    blocked = q.check_no_wakeup(
        census=slice_census(wrapper, leaf_waiting, sleeper),
        harness="openhands-sdk",
        controller=CODEX,
        schedules=OK_SCHEDULES,
        deadline_world_ns=DEADLINE,
        now_world_ns=0,
    )
    assert blocked.verdict == q.BLOCK
    assert 2202 in [b["pid"] for b in blocked.blockers]


def test_i6_ephemeral_fast_forward_pid_in_r1_passes():
    """I-6: controller-registered fast-forward exec sleep PID is exempt via R1."""
    ff_sleep = row(
        2300, 1700, "/usr/bin/sleep", ["sleep", "315360000"],
        state="S", syscall=["230", "0x0"], cgroup="vte-spawn-1.scope",
    )
    # Without ephemeral registration, it blocks; with pid->None in R1, it passes.
    blocked = wakeup_codex(slice_census(ff_sleep))
    assert blocked.verdict == q.BLOCK
    passed = q.check_no_wakeup(
        census=slice_census(ff_sleep),
        harness="codex",
        controller={**CODEX, 2300: None},
        schedules=OK_SCHEDULES,
        deadline_world_ns=DEADLINE,
        now_world_ns=0,
    )
    assert passed.verdict == q.PASS, passed.blockers
    assert rules_by_pid(passed)[2300] == "R1_controller_owned"
