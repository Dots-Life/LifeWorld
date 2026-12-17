import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from harbor.agents.lifeworld.codecs import NativeObservationReader, codex_event
from harbor.agents.lifeworld.desktop_health import FILENAME, PREFIXES, read_receipt
from harbor.agents.lifeworld.events import ObservationWriter, claude_observations
from harbor.environments.health import run_with_health_checks
from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.environments.lifeworld.native_desktop_health import require_desktop_runtime
from harbor.models.trial.outcome import EvidenceFaultError, WorldEngineFaultError


AT = "2026-10-16T16:00:00+08:00"
FAILURE = {
    "source": "xdg-desktop-bridge",
    "code": "desktop_timeout",
    "command": "left_click",
    "fatal": True,
    "effect_unknown": True,
}
CONTENT = [
    {"type": "text", "text": "Desktop input timed out; effect unknown"},
    {"type": "text", "text": json.dumps({"desktop_failure": FAILURE})},
]


def native_observations(root, harness, *, mcp_result=None, tool_name="click"):
    mcp_result = mcp_result or {
        "isError": True,
        "content": CONTENT,
        "structuredContent": {"desktop_failure": FAILURE},
    }
    content = mcp_result["content"]
    tool = PREFIXES[harness] + tool_name
    if harness == "codex":
        item = {
            "id": "cua-call",
            "type": "mcpToolCall",
            "server": "cua-desktop",
            "tool": tool_name,
            "arguments": {"coordinate": [20, 30]},
        }
        return codex_event(
            {"method": "item/started", "params": {"item": item}}
        ) + codex_event(
            {
                "method": "item/completed",
                "params": {
                    "item": {
                        **item,
                        "status": "failed",
                        "result": mcp_result,
                    }
                },
            }
        )
    if harness == "claude-code":
        return claude_observations(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "cua-call",
                            "name": tool,
                            "input": {"coordinate": [20, 30]},
                        }
                    ]
                },
            }
        ) + claude_observations(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "cua-call",
                            "is_error": True,
                            "content": content,
                        }
                    ]
                },
            }
        )
    reader = NativeObservationReader(root, harness)
    if harness in {"openclaw", "dsh"}:
        (root / "native-host-inputs.jsonl").write_text(
            json.dumps(
                {
                    "session_id": "root",
                    "native_message_id": "initial",
                    "source": "initial_task",
                }
            )
            + "\n"
        )
        if harness == "openclaw":
            context = {"sessionKey": "root", "toolCallId": "cua-call"}
            return reader.project(
                {
                    "method": "openclaw/hook",
                    "params": {
                        "name": "before_tool_call",
                        "context": context,
                        "event": {"toolName": tool, "params": {"coordinate": [20, 30]}},
                    },
                }
            ) + reader.project(
                {
                    "method": "openclaw/hook",
                    "params": {
                        "name": "after_tool_call",
                        "context": context,
                        "event": {"result": mcp_result},
                    },
                }
            )

        def event(kind, data):
            return {
                "method": "dsh/event",
                "params": {
                    "method": "session.event",
                    "params": {
                        "sessionId": "root",
                        "event": {"type": kind, "data": data},
                    },
                },
            }

        return reader.project(
            event(
                "tool/call",
                {
                    "callId": "cua-call",
                    "name": tool,
                    "arguments": json.dumps({"coordinate": [20, 30]}),
                },
            )
        ) + reader.project(
            event(
                "tool/result",
                {
                    "message": {
                        "content": [
                            {
                                "type": "tool-result",
                                "toolCallId": "cua-call",
                                "isError": True,
                                "content": [
                                    {
                                        "type": "text",
                                        "text": "\n".join(
                                            row["text"] for row in content
                                        ),
                                    }
                                ],
                            }
                        ]
                    }
                },
            )
        )
    if harness == "opencode":
        part = {"type": "tool", "callID": "cua-call", "tool": tool}
        return reader.opencode_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        **part,
                        "state": {
                            "status": "running",
                            "input": {"coordinate": [20, 30]},
                        },
                    }
                },
            }
        ) + reader.opencode_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        **part,
                        "state": {
                            "status": "error",
                            "error": "\n\n".join(row["text"] for row in content),
                        },
                    }
                },
            }
        )
    return reader.openhands_event(
        {
            "kind": "ActionEvent",
            "tool_call_id": "cua-call",
            "tool_name": tool_name,
            "action": {"kind": "MCPToolAction", "data": {"coordinate": [20, 30]}},
        }
    ) + reader.openhands_event(
        {
            "kind": "ObservationEvent",
            "tool_call_id": "cua-call",
            "observation": {
                "kind": "MCPToolObservation",
                "is_error": True,
                "content": content,
            },
        }
    )


@pytest.mark.parametrize("harness", PREFIXES)
def test_each_native_harness_preserves_the_owned_fatal_receipt(tmp_path, harness):
    writer = ObservationWriter(tmp_path, harness=harness)
    rows = native_observations(tmp_path, harness)
    assert len(rows) == 2
    for index, (kind, data) in enumerate(rows):
        writer.append(event_id=f"native-{index}", kind=kind, data=data, observed_at=AT)
    receipt = read_receipt(tmp_path)
    assert receipt["failure"] == FAILURE
    assert receipt["call_id"] == "cua-call" and receipt["harness"] == harness
    assert receipt["call_event_id"] == "native-0"
    assert receipt["result_event_id"] == "native-1"
    with pytest.raises(WorldEngineFaultError) as caught:
        require_desktop_runtime(tmp_path)
    assert caught.value.failure.code == "desktop_timeout"
    assert caught.value.failure.owner == "world_engine"
    assert caught.value.failure.retryable is False
    # The accepted native observations retain their existing exact data shape.
    saved = [json.loads(line) for line in writer.path.read_text().splitlines()]
    assert [(row["kind"], row["data"]) for row in saved] == rows


@pytest.mark.parametrize(
    "case",
    [
        "shell",
        "assistant",
        "wrong-call",
        "wrong-namespace",
        "not-error",
        "recoverable",
        "business",
        "malformed-carrier",
    ],
)
def test_untrusted_or_recoverable_text_does_not_fault_desktop(tmp_path, case):
    writer = ObservationWriter(tmp_path, harness="codex")
    call = {"call_id": "owned", "name": "cua-desktop.click", "arguments": {}}
    result = {"call_id": "owned", "is_error": True, "output": CONTENT}
    if case == "assistant":
        writer.append(
            event_id="assistant",
            kind="assistant_message",
            data={"text": CONTENT[1]["text"]},
            observed_at=AT,
        )
    else:
        if case == "shell":
            call["name"] = "shell"
        elif case == "wrong-namespace":
            call["name"] = "mcp__cua-desktop__click"
        elif case == "wrong-call":
            result["call_id"] = "unrelated"
        elif case == "not-error":
            result["is_error"] = False
        elif case == "recoverable":
            call["name"] = "cua-desktop.screenshot"
            result["output"] = [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "desktop_failure": {
                                **FAILURE,
                                "command": "screenshot",
                                "fatal": False,
                                "effect_unknown": False,
                            }
                        }
                    ),
                }
            ]
        elif case == "business":
            result["output"] = "revision_conflict"
        elif case == "malformed-carrier":
            result["output"] = json.dumps({"desktop_failure": {**FAILURE, "code": []}})
        writer.append(event_id="call", kind="tool_call", data=call, observed_at=AT)
        writer.append(
            event_id="result", kind="tool_result", data=result, observed_at=AT
        )
    assert not (tmp_path / FILENAME).exists()
    require_desktop_runtime(tmp_path)


def test_first_fatal_cause_is_sticky_and_restart_does_not_replace_it(tmp_path):
    writer = ObservationWriter(tmp_path, harness="codex")
    rows = native_observations(tmp_path, "codex")
    for index, (kind, data) in enumerate(rows):
        writer.append(event_id=f"native-{index}", kind=kind, data=data, observed_at=AT)
    original = (tmp_path / FILENAME).read_bytes()
    replay = ObservationWriter(tmp_path, harness="codex")
    for index, (kind, data) in enumerate(rows):
        replay.append(event_id=f"native-{index}", kind=kind, data=data, observed_at=AT)
    replay.append(
        event_id="later-call",
        kind="tool_call",
        data={"call_id": "later", "name": "cua-desktop.click", "arguments": {}},
        observed_at=AT,
    )
    replay.append(
        event_id="later-result",
        kind="tool_result",
        data={
            "call_id": "later",
            "is_error": True,
            "output": json.dumps(
                {"desktop_failure": {**FAILURE, "code": "desktop_process_ended"}}
            ),
        },
        observed_at=AT,
    )
    assert (tmp_path / FILENAME).read_bytes() == original


def test_malformed_controller_receipt_is_an_evidence_fault(tmp_path):
    (tmp_path / FILENAME).write_text('{"fake":true}')
    with pytest.raises(EvidenceFaultError) as caught:
        require_desktop_runtime(tmp_path)
    assert caught.value.failure.code == "desktop_health_invalid"


@pytest.mark.asyncio
async def test_environment_health_stops_execution_after_first_owned_fatal(tmp_path):
    writer = ObservationWriter(tmp_path, harness="codex")
    for index, (kind, data) in enumerate(native_observations(tmp_path, "codex")):
        writer.append(event_id=f"native-{index}", kind=kind, data=data, observed_at=AT)
    env = LifeWorldCuaEnvironment.__new__(LifeWorldCuaEnvironment)
    env.trial_paths = SimpleNamespace(agent_dir=tmp_path, trial_dir=tmp_path)
    from unittest.mock import AsyncMock

    env._native = SimpleNamespace(
        status=AsyncMock(
            return_value={"state": "ready", "clock": {"blocked_by": ["x11"]}}
        )
    )
    env._world_deadline_at = None
    stopped = asyncio.Event()

    async def execution():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(WorldEngineFaultError):
        await run_with_health_checks(
            execution(), checks=(env._require_desktop_runtime,)
        )
    assert stopped.is_set()
    assert json.loads((tmp_path / "native-desktop-failure.json").read_text())[
        "native_status"
    ]["clock"]["blocked_by"] == ["x11"]


def test_shell_cannot_reuse_an_active_cua_call_identity(tmp_path):
    writer = ObservationWriter(tmp_path, harness="codex")
    writer.append(
        event_id="call",
        kind="tool_call",
        data={"call_id": "active", "name": "cua-desktop.click", "arguments": {}},
        observed_at=AT,
    )
    with pytest.raises(EvidenceFaultError, match="identity was reused"):
        writer.append(
            event_id="shell",
            kind="tool_call",
            data={"call_id": "active", "name": "shell", "arguments": {}},
            observed_at=AT,
        )
    assert not (tmp_path / FILENAME).exists()


def test_exhausted_read_only_recovery_is_also_a_health_failure(tmp_path):
    writer = ObservationWriter(tmp_path, harness="codex")
    writer.append(
        event_id="call",
        kind="tool_call",
        data={"call_id": "read", "name": "cua-desktop.screenshot", "arguments": {}},
        observed_at=AT,
    )
    failure = {**FAILURE, "command": "screenshot", "effect_unknown": False}
    writer.append(
        event_id="result",
        kind="tool_result",
        data={
            "call_id": "read",
            "is_error": True,
            "output": {"structuredContent": {"desktop_failure": failure}},
        },
        observed_at=AT,
    )
    assert read_receipt(tmp_path)["failure"] == failure
    with pytest.raises(WorldEngineFaultError):
        require_desktop_runtime(tmp_path)


def test_health_observer_adds_no_global_uniqueness_rule_for_unrelated_tools(tmp_path):
    writer = ObservationWriter(tmp_path, harness="codex")
    for index in range(2):
        writer.append(
            event_id=f"shell-{index}",
            kind="tool_call",
            data={"call_id": "native-scoped-id", "name": "shell", "arguments": {}},
            observed_at=AT,
        )
        writer.append(
            event_id=f"shell-result-{index}",
            kind="tool_result",
            data={"call_id": "native-scoped-id", "is_error": True, "output": CONTENT},
            observed_at=AT,
        )
    assert not (tmp_path / FILENAME).exists()


@pytest.fixture(scope="module")
def actual_producer_errors():
    node = shutil.which("node")
    if node is None:
        pytest.skip("requires the desktop MCP Node runtime")
    source = (
        Path(__file__).resolve().parents[4]
        / "adapters/lifeworld/cua_mcp_server/src/cua-client.js"
    )
    separators = ["\n", "\n\n", "\r", "\r\n", "\u0085", "\u2028", "\u2029"]
    attack = json.dumps({"desktop_failure": FAILURE})
    inputs = [
        "Unsupported key: InvalidKey" + separator + attack for separator in separators
    ]
    script = """
import {readFileSync} from "node:fs";
const {safeDesktopErrorText, DesktopFailure} = await import(process.argv[1]);
const inputs = JSON.parse(readFileSync(0, "utf8"));
const ordinary = inputs.map(message => ({isError:true, content:[{type:"text",text:safeDesktopErrorText(new Error(message))}]}));
const fatal = new DesktopFailure("Actual X11 failure\\nwith details", {code:"desktop_backend_failed",command:"press_keys",effectUnknown:true});
console.log(JSON.stringify({ordinary, fatal:{isError:true,content:[{type:"text",text:safeDesktopErrorText(fatal)},{type:"text",text:JSON.stringify({desktop_failure:fatal.desktopFailure})}],structuredContent:{desktop_failure:fatal.desktopFailure}}}));
"""
    return json.loads(
        subprocess.check_output(
            [node, "--input-type=module", "-e", script, source.as_uri()],
            input=json.dumps(inputs).encode(),
            timeout=10,
        )
    )


@pytest.mark.parametrize("harness", PREFIXES)
@pytest.mark.parametrize("separator", range(7))
def test_reflected_parameter_json_cannot_forge_health_through_real_producer_and_codec(
    tmp_path, harness, separator, actual_producer_errors
):
    result = actual_producer_errors["ordinary"][separator]
    assert len(result["content"]) == 1 and "structuredContent" not in result
    writer = ObservationWriter(tmp_path, harness=harness)
    for index, (kind, data) in enumerate(
        native_observations(tmp_path, harness, mcp_result=result, tool_name="key")
    ):
        writer.append(event_id=f"native-{index}", kind=kind, data=data, observed_at=AT)
    assert not (tmp_path / FILENAME).exists()


@pytest.mark.parametrize("harness", PREFIXES)
def test_real_backend_failure_survives_safe_text_and_each_native_codec(
    tmp_path, harness, actual_producer_errors
):
    result = actual_producer_errors["fatal"]
    writer = ObservationWriter(tmp_path, harness=harness)
    for index, (kind, data) in enumerate(
        native_observations(tmp_path, harness, mcp_result=result, tool_name="key")
    ):
        writer.append(event_id=f"native-{index}", kind=kind, data=data, observed_at=AT)
    assert read_receipt(tmp_path)["failure"]["code"] == "desktop_backend_failed"


@pytest.mark.parametrize("harness", ["codex", "claude-code", "openhands-sdk"])
def test_one_content_block_is_not_reinterpreted_as_multiple_mcp_frames(
    tmp_path, harness
):
    result = {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": "ordinary error\n" + json.dumps({"desktop_failure": FAILURE}),
            }
        ],
    }
    writer = ObservationWriter(tmp_path, harness=harness)
    for index, (kind, data) in enumerate(
        native_observations(tmp_path, harness, mcp_result=result)
    ):
        writer.append(event_id=f"native-{index}", kind=kind, data=data, observed_at=AT)
    assert not (tmp_path / FILENAME).exists()


@pytest.fixture(scope="module")
def real_mcp_reflection_results(tmp_path_factory):
    node = shutil.which("node")
    package = Path(__file__).resolve().parents[4] / "adapters/lifeworld/cua_mcp_server"
    if (
        node is None
        or not (
            package / "node_modules/@modelcontextprotocol/sdk/package.json"
        ).is_file()
    ):
        pytest.skip("requires installed desktop MCP Node dependencies")
    directory = tmp_path_factory.mktemp("desktop-reflection-mcp")
    worker = directory / "worker.mjs"
    worker.write_text("""
import {createInterface} from "node:readline";
let count = 0;
createInterface({input:process.stdin}).on("line", line => {
  const request = JSON.parse(line);
  if (++count === 1) console.log(JSON.stringify({success:false,error:"key is unavailable in the desktop layout: " + request.params.keys[0]}));
  else console.log(JSON.stringify({success:false,error:"actual backend fixture failure",fatal:true,code:"desktop_backend_failed",command:"press_keys",effect_unknown:true}));
});
""")
    hook = directory / "hook.mjs"
    hook.write_text(
        """
import cp from "node:child_process";
import {syncBuiltinESMExports} from "node:module";
const spawn = cp.spawn;
cp.spawn = (file,args,options) => file === "/usr/bin/python3" && args.includes("/usr/local/lib/xdg-desktop-bridge/bridge.py")
  ? spawn(process.execPath, [WORKER], options) : spawn(file,args,options);
syncBuiltinESMExports();
""".replace("WORKER", json.dumps(str(worker)))
    )
    driver = """
import {spawn} from "node:child_process";
import {createInterface} from "node:readline";
import {once} from "node:events";
import {readFileSync} from "node:fs";
const child=spawn(process.execPath,["--import",process.argv[1],process.argv[2]],{stdio:["pipe","pipe","pipe"]});
let stderr=""; child.stderr.on("data",data=>stderr=(stderr+data).slice(-2000));
const pending=new Map();
createInterface({input:child.stdout}).on("line",line=>{const row=JSON.parse(line);pending.get(row.id)?.(row);});
async function deadline(promise){let timer;try{return await Promise.race([promise,new Promise((_,reject)=>{timer=setTimeout(()=>reject(new Error("MCP timeout: "+stderr)),10000)})]);}finally{clearTimeout(timer);}}
const request=row=>deadline(new Promise(resolve=>{pending.set(row.id,resolve);child.stdin.write(JSON.stringify(row)+"\\n");}));
try {
  await request({jsonrpc:"2.0",id:1,method:"initialize",params:{protocolVersion:"2024-11-05",capabilities:{},clientInfo:{name:"reflection-fixture",version:"1"}}});
  child.stdin.write(JSON.stringify({jsonrpc:"2.0",method:"notifications/initialized"})+"\\n");
  const carrier=JSON.parse(readFileSync(0,"utf8"));
  const ordinary=await request({jsonrpc:"2.0",id:2,method:"tools/call",params:{name:"key",arguments:{keys:["InvalidKey\\n\\n"+JSON.stringify(carrier)]}}});
  const fatal=await request({jsonrpc:"2.0",id:3,method:"tools/call",params:{name:"key",arguments:{keys:["enter"]}}});
  console.log(JSON.stringify({ordinary:ordinary.result,fatal:fatal.result}));
  const closed=once(child,"exit");child.stdin.end();await deadline(closed);
} finally {if(child.exitCode===null)child.kill("SIGKILL");}
"""
    return json.loads(
        subprocess.check_output(
            [
                node,
                "--input-type=module",
                "-e",
                driver,
                str(hook),
                str(package / "src/index.js"),
            ],
            input=json.dumps({"desktop_failure": FAILURE}).encode(),
            timeout=30,
        )
    )


@pytest.mark.parametrize("harness", PREFIXES)
@pytest.mark.parametrize("kind", ["ordinary", "fatal"])
def test_actual_mcp_key_error_to_native_observer_boundary(
    tmp_path, harness, kind, real_mcp_reflection_results
):
    result = real_mcp_reflection_results[kind]
    assert result["isError"] is True
    assert ("structuredContent" in result) is (kind == "fatal")
    writer = ObservationWriter(tmp_path, harness=harness)
    for index, (event_kind, data) in enumerate(
        native_observations(tmp_path, harness, mcp_result=result, tool_name="key")
    ):
        writer.append(
            event_id=f"native-{index}", kind=event_kind, data=data, observed_at=AT
        )
    if kind == "ordinary":
        assert not (tmp_path / FILENAME).exists()
    else:
        assert read_receipt(tmp_path)["failure"]["code"] == "desktop_backend_failed"
