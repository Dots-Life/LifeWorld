"""Session quiescence: when a Trial may end without an agent marker (I-17).

A Trial settles as ``session_quiescent`` exactly when ALL of these hold at
one evaluation point, before both the real and the world deadline:

1. ``turn_ended``      The agent's turn ended, its final text was delivered
                       to the user and no native input is queued or running.
2. ``user_done``       The user simulator, given that delivery, chose
                       ``no_reply``; or the acknowledgement rule below holds.
                       ``deferred`` (the simulator scheduled its own
                       follow-up, I-18) always blocks.
3. ``world_silent``    The World Engine proves (``GET /quiescence`` on one
                       durable cut) that nothing can still make the user
                       simulator write to the agent before the deadline.
4. ``no_wakeup``       The agent has no pending self-wakeup: no live harness
                       schedule due before the deadline, no live process in
                       the user slice that could start a harness continuation
                       (GUI application trees and platform tooling excluded),
                       no user crontab/at.

Precision is by construction: each check returns a three-valued verdict
(``pass`` / ``block`` / ``unknown``) and only a unanimous ``pass`` settles.
Missing or unreadable evidence is ``unknown`` and is re-evaluated at the next
event; the world deadline remains the fallback.

Acknowledgement rule (condition 2). An acknowledgement (e.g. "好的谢谢") is a
reply that adds no request, question, decision or correction. It goes back to
the agent, whose next reply is again evaluated. Let ``k`` be the number of
consecutive simulator acknowledgements since the last non-acknowledgement
user turn. When ``k >= 2`` and the agent's latest reply contains no new
deliverable, condition 2 holds as if ``no_reply`` had been chosen. "No new
deliverable" is decided mechanically and conservatively: the agent's turn
made no tool call and its text is at most ``ACK_REPLY_MAX_CHARS`` characters.
Termination: the simulator is the only source of new work in an ack loop; two
consecutive acknowledgements followed by an agent reply that did nothing
cannot have changed anything the user could react to, so continuing would
only repeat pleasantries. The loop is bounded: at most two acknowledgement
round trips after the last substantive turn before condition 2 holds.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PASS, BLOCK, UNKNOWN = "pass", "block", "unknown"
# ``deferred`` (I-18): the simulator registered its own follow-up in this turn,
# so it will speak again later. It never satisfies condition 2; condition 3
# independently sees the pending follow-up in the World until it fires.
OUTCOMES = frozenset({"continue", "acknowledge", "no_reply", "deferred"})
ACK_REPLY_MAX_CHARS = 120
SCHEMA_ID = "lifeworld.session-quiescence"

# Platform-wide rollback switch; ``marker`` forces the old [DONE] contract.
COMPLETION_MODE_ENV = "LIFEWORLD_COMPLETION_MODE"
# ``1`` records shadow verdicts under marker completion without acting.
SHADOW_ENV = "LIFEWORLD_QUIESCENCE_SHADOW"


def resolve_completion(task_value: str | None, *, env=None) -> str:
    """Effective completion mode: env override, else task, else ``marker``."""
    env = os.environ if env is None else env
    override = env.get(COMPLETION_MODE_ENV, "task").strip() or "task"
    if override not in {"task", "marker"}:
        raise ValueError(f"{COMPLETION_MODE_ENV} must be 'task' or 'marker'")
    if override == "marker":
        return "marker"
    if task_value in (None, "marker"):
        return "marker"
    if task_value != "quiescence":
        raise ValueError("agent_runtime.completion must be 'marker' or 'quiescence'")
    return "quiescence"


def shadow_enabled(*, env=None) -> bool:
    env = os.environ if env is None else env
    return env.get(SHADOW_ENV, "0") == "1"


@dataclass(frozen=True)
class Check:
    name: str
    verdict: str
    evidence: dict[str, Any] = field(default_factory=dict)
    blockers: tuple[dict[str, Any], ...] = ()

    def as_dict(self):
        return {
            "name": self.name,
            "verdict": self.verdict,
            "blockers": list(self.blockers),
            "evidence": self.evidence,
        }


# ------------------------------------------------------------------ check 1+2


@dataclass
class DialogueLedger:
    """Agent-turn/simulator-outcome history for conditions 1 and 2."""

    consecutive_acks: int = 0
    last_outcome: str | None = None
    last_turn_id: str | None = None
    last_agent_text: str | None = None
    last_turn_had_tool_calls: bool | None = None

    def record_delivery(self, turn_id, text, outcome, *, had_tool_calls):
        if outcome not in OUTCOMES:
            raise ValueError("unknown simulator outcome")
        # The agent reply being judged is this delivery; ack counting refers
        # to the simulator's replies before it.
        prior_acks = self.consecutive_acks
        self.last_turn_id, self.last_agent_text = turn_id, text
        self.last_turn_had_tool_calls = had_tool_calls
        self.last_outcome = outcome
        self.prior_acks = prior_acks
        self.consecutive_acks = prior_acks + 1 if outcome == "acknowledge" else 0

    def no_new_deliverable(self) -> bool | None:
        if self.last_turn_had_tool_calls is None or self.last_agent_text is None:
            return None
        return (
            not self.last_turn_had_tool_calls
            and len(self.last_agent_text.strip()) <= ACK_REPLY_MAX_CHARS
        )


def check_user_done(ledger: DialogueLedger) -> Check:
    evidence = {
        "last_outcome": ledger.last_outcome,
        "turn_id": ledger.last_turn_id,
        "acks_before_this_reply": getattr(ledger, "prior_acks", 0),
        "agent_reply_tool_calls": ledger.last_turn_had_tool_calls,
        "agent_reply_chars": len((ledger.last_agent_text or "").strip()),
    }
    if ledger.last_outcome == "no_reply":
        return Check("user_done", PASS, evidence)
    if ledger.last_outcome == "acknowledge" and getattr(ledger, "prior_acks", 0) >= 1:
        # The simulator acknowledged twice in a row (this outcome and the
        # previous one). Judge the agent reply that was acknowledged.
        quiet = ledger.no_new_deliverable()
        if quiet is None:
            return Check("user_done", UNKNOWN, evidence)
        if quiet:
            return Check("user_done", PASS, {**evidence, "rule": "ack_loop"})
    if ledger.last_outcome is None:
        return Check("user_done", UNKNOWN, evidence)
    if ledger.last_outcome == "deferred":
        return Check(
            "user_done",
            BLOCK,
            evidence,
            ({"kind": "user_followup_scheduled", "outcome": "deferred"},),
        )
    return Check(
        "user_done",
        BLOCK,
        evidence,
        ({"kind": "user_will_reply", "outcome": ledger.last_outcome},),
    )


def check_turn_ended(*, turn_ended, delivered, pending_native_inputs) -> Check:
    evidence = {
        "turn_ended": turn_ended,
        "final_delivered": delivered,
        "pending_native_inputs": pending_native_inputs,
    }
    if turn_ended is None or delivered is None or pending_native_inputs is None:
        return Check("turn_ended", UNKNOWN, evidence)
    blockers = []
    if not turn_ended:
        blockers.append({"kind": "agent_turn_running"})
    if not delivered:
        blockers.append({"kind": "final_text_not_delivered"})
    if pending_native_inputs:
        blockers.append({"kind": "native_input_pending"})
    return Check("turn_ended", BLOCK if blockers else PASS, evidence, tuple(blockers))


# ------------------------------------------------------------------- check 3


def check_world_silent(payload) -> Check:
    if not isinstance(payload, dict) or payload.get("schema_id") != (
        "lifeworld.quiescence"
    ):
        return Check(
            "world_silent",
            UNKNOWN,
            {"error": "quiescence query unavailable or malformed"},
        )
    if type(payload.get("quiescent")) is not bool or not isinstance(
        payload.get("blockers"), list
    ):
        return Check("world_silent", UNKNOWN, {"payload": payload})
    evidence = {
        "cut": payload.get("cut"),
        "world_time": payload.get("world_time"),
        "engine_cost_ns": payload.get("engine_cost_ns"),
        **(payload.get("evidence") or {}),
    }
    if payload["quiescent"] and not payload["blockers"]:
        return Check("world_silent", PASS, evidence)
    if payload["quiescent"] != (not payload["blockers"]):
        return Check("world_silent", UNKNOWN, {**evidence, "error": "inconsistent"})
    return Check("world_silent", BLOCK, evidence, tuple(payload["blockers"]))


# ------------------------------------------------------------------- check 4

# Condition 4 asks one question: can anything still deliver input into the
# agent's session? Only three things can: a harness-native scheduler (ledger
# above), a harness continuation entry point (``opencode run --attach``,
# ``codex queue``/``exec resume``, ``claude --resume`` ...), and the user
# simulator (condition 3). Continuation entry points and schedulers are only
# ever started by a shell, an interpreter, a user script, cron/at or the harness
# itself, so those must always count. GUI applications (browsers, office
# suites, viewers, terminal emulators) cannot write to the agent session, so
# their process trees do not count, whoever launched them.
#
# The guest census covers every process in the user slice: the agent scopes
# (``session-2.scope``, ``vte-spawn-1.scope``, ``app-cron.scope``) AND the
# desktop cgroup, where a command typed into a GUI terminal runs. Each live
# (non-zombie) row is classified once, first matching rule wins; identities
# are kernel identities ``(pid, start_ticks)``, executable paths
# (``/proc/<pid>/exe``, which the process cannot choose) and the parent chain,
# never a model-chosen command name:
#
# R1 controller-owned: present in the baseline census taken when the native
#    session started, before any agent input exists (harness, bridges, MCP
#    servers, ``opencode serve``), and NOT in the desktop cgroup (the slice
#    root, ``.``). A desktop process keeps its identity across ``exec``, so a
#    terminal shell already open at baseline into which the agent later types
#    ``exec sleep 3600; ...`` would otherwise stay exempt; desktop processes
#    are therefore excluded only by R4-R6, whenever they started.
# R2 system service: uid 0 in ``app-cron.scope`` (the cron daemon and root
#    system jobs; user crontab jobs run as uid 1000 and are agent work).
# R3 OpenHands only: the SDK's persistent terminal, i.e. a shell whose parent
#    is R1, that has no children and is blocked reading its terminal.
# R4 platform tooling: the desktop-control worker and the MCP connectors the
#    platform installs (``PLATFORM_TOOLS``: exact interpreter + root-owned
#    entry script argv) AND whose parent is trusted: an R1 process, another R4
#    process, or the root process channel that launched the R1 harness. Only
#    the process itself is excluded; anything it runs (``run_command`` shells)
#    is classified on its own. Started lazily on the first desktop tool call,
#    i.e. after the baseline, so R1 cannot cover it.
# R5 GUI application: executable installed at a system desktop-application
#    location (``GUI_APP_PREFIXES``/``GUI_APP_EXECUTABLES``: Chrome, LibreOffice,
#    Xfce session/panel/desktop/file manager/terminal, viewers, WebKit helpers)
#    or a platform product client (``client_runtime.py`` with its root-owned
#    configuration). Excluded whether launched from the desktop or a shell.
# R6 GUI helper: an inert helper binary (``GUI_INERT_HELPERS``, e.g. the
#    ``cat`` pipes Chrome spawns) whose parent is R5 or R6.
# Everything else alive counts as agent work and blocks, whatever its state
# (runnable, timer sleep, blocked on I/O): in particular every shell,
# interpreter, ``sleep``/``timeout``/``nohup``, cron/at job, harness CLI and
# any executable under the home directory or /tmp -- including a shell running
# inside a GUI terminal, or a shell whose child is a GUI app (the app subtree
# is excluded, the shell is not). A child of a GUI application is excluded
# only when it is itself R5/R6, so ``xfce4-terminal -x timeout 3600 ...``
# still blocks. Unknown binaries are never excluded: the rule only errs
# towards "not quiescent", and the shadow log names each blocker.
#
# Residual (documented, not exploitable by accident): R4 and the product-client
# part of R5 match an interpreter's argv, which a process can rewrite in its
# own memory; R4 additionally requires a trusted parent.

_READ_SYSCALLS = frozenset({"0", "7", "270", "271"})  # read, poll, pselect6, ppoll
_WAIT_SYSCALLS = frozenset({"61", "247"})  # wait4, waitid
_SHELL_NAMES = frozenset({"bash", "sh", "dash"})

CENSUS_COVERAGE = "user_slice"
DESKTOP_CGROUP = "."  # the user-slice root: xfce4-session and its children

_PYTHON_EXE = re.compile(r"/usr/bin/python3(\.\d+)?")
_NODE_EXE = "/usr/local/bin/node"
# (interpreter predicate, fixed argv prefix, allowed argv suffixes)
PLATFORM_TOOLS = (
    (
        "screen_connector_worker",
        _PYTHON_EXE.fullmatch,
        ("/usr/bin/python3", "-u", "/usr/local/lib/xdg-desktop-bridge/bridge.py"),
        ((), ("--worker",)),
    ),
    (
        "screen_connector_mcp",
        _NODE_EXE.__eq__,
        ("node", "/usr/local/libexec/xdg-desktop-bridge/src/index.js"),
        ((), ("--list-tools",)),
    ),
    (
        "app_connector_mcp",
        _NODE_EXE.__eq__,
        ("node", "/usr/local/libexec/app-connector/src/index.js"),
        None,  # one app id, optionally followed by --list-tools
    ),
)
_APP_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")

# System desktop-application install locations in the native guest image
# (world-engine harbor/native_guest: google-chrome-stable, libreoffice-*,
# xfce4*, thunar, mousepad, ristretto, evince, xarchiver, galculator, WebKit).
GUI_APP_PREFIXES = (
    "/opt/google/chrome/",
    "/usr/lib/chromium/",
    "/usr/lib/chromium-browser/",
    "/usr/lib/libreoffice/program/",
    "/usr/lib/x86_64-linux-gnu/xfce4/",
    "/usr/lib/x86_64-linux-gnu/webkit2gtk-4.1/",
)
GUI_APP_EXECUTABLES = frozenset(
    {
        "/usr/bin/Xvfb",
        "/usr/bin/dbus-daemon",
        "/usr/bin/xfce4-session",
        "/usr/bin/xfwm4",
        "/usr/bin/xfce4-panel",
        "/usr/bin/xfdesktop",
        "/usr/bin/xfsettingsd",
        "/usr/bin/xfce4-settings-manager",
        "/usr/bin/xfce4-appfinder",
        "/usr/bin/xfce4-about",
        "/usr/bin/xfce4-terminal",
        "/usr/bin/xmessage",
        "/usr/bin/Thunar",
        "/usr/bin/thunar",
        "/usr/bin/mousepad",
        "/usr/bin/ristretto",
        "/usr/bin/evince",
        "/usr/libexec/evinced",
        "/usr/bin/xarchiver",
        "/usr/bin/galculator",
        "/usr/libexec/dconf-service",
        # Session key agent started by the desktop session (daemonized,
        # re-parented to init); it cannot deliver input to the agent session.
        "/usr/bin/gpg-agent",
    }
)
_PRODUCT_CLIENT = ("/usr/bin/python3", "/usr/local/lib/product-clients/client_runtime.py")
_PRODUCT_CONFIG = re.compile(r"/etc/app-connector/clients/[a-z][a-z0-9_-]{0,63}\.json")
GUI_INERT_HELPERS = frozenset({"/usr/bin/cat"})


def identity(row):
    return row.get("pid"), row.get("start_ticks")


def _argv(row):
    return tuple(row.get("argv") or ())


def platform_tool(row):
    """Name of the platform tool this row runs, or ``None`` (rule R4 shape)."""
    exe, argv = str(row.get("exe") or ""), _argv(row)
    for name, interpreter, prefix, suffixes in PLATFORM_TOOLS:
        if not interpreter(exe) or argv[: len(prefix)] != prefix:
            continue
        rest = argv[len(prefix):]
        if suffixes is None:
            if len(rest) in (1, 2) and _APP_ID.fullmatch(rest[0]) and rest[1:] in (
                (),
                ("--list-tools",),
            ):
                return name
        elif rest in suffixes:
            return name
    return None


def gui_application(row):
    """True for a system-installed desktop application process (rule R5)."""
    exe, argv = str(row.get("exe") or ""), _argv(row)
    if exe in GUI_APP_EXECUTABLES or exe.startswith(GUI_APP_PREFIXES):
        return True
    return (
        bool(_PYTHON_EXE.fullmatch(exe))
        and len(argv) == 3
        and argv[:2] == _PRODUCT_CLIENT
        and bool(_PRODUCT_CONFIG.fullmatch(argv[2]))
    )


def classify_processes(census, *, harness, controller):
    """Split census rows into (internal, agent) with the rule applied to each.

    ``controller`` maps pid -> start_ticks (``None`` when the controller knows
    the pid but has not yet seen its start time; then the pid alone matches,
    which is exact while the controller still owns that live process).
    """
    rows = [row for row in census.get("processes") or () if row.get("state") != "Z"]
    by_pid = {row.get("pid"): row for row in rows}
    children = {}
    for row in rows:
        children.setdefault(row.get("ppid"), []).append(row.get("pid"))

    def owned(row):
        pid, start = identity(row)
        return pid in controller and controller[pid] in (None, start)

    # The root process channel: the out-of-slice parent of R1 processes
    # (pid 1, which adopts orphans, is never trusted).
    channel = {
        row.get("ppid")
        for row in rows
        if owned(row)
        and row.get("cgroup") != DESKTOP_CGROUP
        and row.get("ppid") not in by_pid
        and row.get("ppid") != 1
    }
    rules: dict[Any, str | None] = {}

    def _is_shell(proc):
        return str(proc.get("exe") or "").rsplit("/", 1)[-1] in _SHELL_NAMES

    def _is_idle_leaf_shell(proc):
        return (
            _is_shell(proc)
            and not children.get(proc.get("pid"))
            and proc.get("state") == "S"
            and (proc.get("syscall") or [None])[0] in _READ_SYSCALLS
        )

    def _is_openhands_idle_shell_chain(proc, proc_parent):
        """Match OpenHands' persistent terminal (1-level or 2-level idle bash -i)."""
        if harness != "openhands-sdk" or proc_parent is None or not _is_shell(proc):
            return False
        # 1-level: R1 -> idle leaf shell
        if owned(proc_parent) and _is_idle_leaf_shell(proc):
            return True
        # 2-level parent: R1 -> waiting wrapper shell -> single idle leaf shell
        proc_children = children.get(proc.get("pid")) or ()
        if (
            owned(proc_parent)
            and len(proc_children) == 1
            and proc.get("state") == "S"
            and (proc.get("syscall") or [None])[0] in _WAIT_SYSCALLS
        ):
            sole_child = by_pid.get(proc_children[0])
            if sole_child is not None and _is_idle_leaf_shell(sole_child):
                return True
        # 2-level leaf: R1 -> waiting wrapper shell -> this idle leaf shell
        grandparent = by_pid.get(proc_parent.get("ppid"))
        parent_children = children.get(proc_parent.get("pid")) or ()
        if (
            grandparent is not None
            and owned(grandparent)
            and _is_shell(proc_parent)
            and len(parent_children) == 1
            and proc_parent.get("state") == "S"
            and (proc_parent.get("syscall") or [None])[0] in _WAIT_SYSCALLS
            and _is_idle_leaf_shell(proc)
        ):
            return True
        return False

    def rule_of(row, depth=0):
        pid = row.get("pid")
        if pid in rules:
            return rules[pid]
        rules[pid] = None  # cycle guard (pid reuse races); resolved below
        parent = by_pid.get(row.get("ppid"))
        parent_rule = (
            rule_of(parent, depth + 1) if parent is not None and depth < 64 else None
        )
        rule = None
        if owned(row) and row.get("cgroup") != DESKTOP_CGROUP:
            rule = "R1_controller_owned"
        elif row.get("uid") == 0 and str(row.get("cgroup", "")).startswith(
            "app-cron.scope"
        ):
            rule = "R2_system_cron"
        elif _is_openhands_idle_shell_chain(row, parent):
            rule = "R3_openhands_idle_terminal"
        elif platform_tool(row) and (
            row.get("ppid") in channel
            or parent_rule in {"R1_controller_owned", "R4_platform_tool"}
        ):
            rule = "R4_platform_tool"
        elif gui_application(row):
            rule = "R5_gui_application"
        elif str(row.get("exe") or "") in GUI_INERT_HELPERS and parent_rule in {
            "R5_gui_application",
            "R6_gui_helper",
        }:
            rule = "R6_gui_helper"
        rules[pid] = rule
        return rule

    internal, agent = [], []
    for row in rows:
        rule = rule_of(row)
        if rule is None:
            agent.append(
                {
                    key: row.get(key)
                    for key in (
                        "pid",
                        "ppid",
                        "start_ticks",
                        "uid",
                        "state",
                        "comm",
                        "exe",
                        "argv",
                        "wchan",
                        "syscall",
                        "cgroup",
                    )
                }
            )
        else:
            internal.append(
                {
                    "rule": rule,
                    "pid": row.get("pid"),
                    "comm": row.get("comm"),
                    "exe": row.get("exe"),
                    "cgroup": row.get("cgroup"),
                }
            )
    return internal, agent


def check_no_wakeup(
    *,
    census,
    harness,
    controller,
    schedules,
    deadline_world_ns,
    now_world_ns,
) -> Check:
    """Condition 4 from the guest census and the harness schedule ledger."""
    evidence: dict[str, Any] = {
        "harness": harness,
        "deadline_world_ns": deadline_world_ns,
        "now_world_ns": now_world_ns,
    }
    blockers: list[dict[str, Any]] = []
    unknown: list[str] = []
    # (a) Harness-native schedules: every entry that has not fired and is not
    # cancelled, due at or before the world deadline. Unknown due => blocks.
    if not isinstance(schedules, dict) or schedules.get("status") != "ok":
        unknown.append("harness_schedules_unavailable")
        evidence["schedules"] = schedules
    else:
        evidence["schedules"] = {
            key: schedules.get(key)
            for key in ("source", "active", "cancelled", "fired", "incomplete")
        }
        for job in schedules.get("active", ()):
            due = job.get("next_due_world_ns")
            if due is None or deadline_world_ns is None or due <= deadline_world_ns:
                blockers.append({"kind": "harness_schedule", **job})
        if schedules.get("incomplete"):
            unknown.append("harness_schedule_evidence_incomplete")
    # (b)/(c) Live processes and durable OS schedules in the agent cgroups.
    if not isinstance(census, dict) or census.get("complete") is not True:
        unknown.append("agent_census_unavailable")
        evidence["census"] = census if isinstance(census, dict) else None
    else:
        if census.get("coverage") != CENSUS_COVERAGE:
            # A guest that only reads the agent scopes cannot see a shell
            # typed into a GUI terminal: its census can block but not pass.
            unknown.append("agent_census_lacks_desktop_coverage")
        internal, agent = classify_processes(
            census, harness=harness, controller=controller
        )
        for row in agent:
            blockers.append({"kind": "agent_process", **row})
        crontab = census.get("user_crontab")
        if crontab is not None and any(
            line.strip() and not line.lstrip().startswith("#")
            for line in crontab.splitlines()
        ):
            blockers.append({"kind": "user_crontab", "content": crontab[:2000]})
        for job in census.get("at_jobs") or ():
            blockers.append({"kind": "at_job", "job": job})
        evidence["census"] = {
            "coverage": census.get("coverage"),
            "scopes": census.get("scopes"),
            "observed_ns": census.get("observed_ns"),
            "world_time_ns": census.get("world_time_ns"),
            "guest_cost_ns": census.get("cost_ns"),
            "harness_internal": internal,
            "agent_process_count": len(agent),
        }
    if blockers:
        return Check(
            "no_wakeup", BLOCK, {**evidence, "unknown": unknown}, tuple(blockers)
        )
    if unknown:
        return Check("no_wakeup", UNKNOWN, {**evidence, "unknown": unknown})
    return Check("no_wakeup", PASS, evidence)


# --------------------------------------------------------------- decision


def decide(checks: list[Check]) -> dict[str, Any]:
    verdicts = {check.name: check.verdict for check in checks}
    if set(verdicts) != {"turn_ended", "user_done", "world_silent", "no_wakeup"}:
        raise ValueError("quiescence requires exactly the four checks")
    quiescent = all(v == PASS for v in verdicts.values())
    return {
        "quiescent": quiescent,
        "verdict": "quiescent"
        if quiescent
        else "unknown"
        if UNKNOWN in verdicts.values() and BLOCK not in verdicts.values()
        else "blocked",
        "checks": [check.as_dict() for check in checks],
        "blockers": [
            {"check": check.name, **row} for check in checks for row in check.blockers
        ],
    }


def append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str))
    os.replace(temporary, path)


def now_iso():
    return datetime.now(UTC).isoformat()


def perf_ns():
    return time.perf_counter_ns()
