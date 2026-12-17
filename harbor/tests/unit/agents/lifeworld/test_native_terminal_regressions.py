"""Terminal admission, cancellation ownership, and native generation failures."""

import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import harbor_cua
import pytest
from harbor_cua.explicit_turn import ExplicitTurnProtocol
from harbor_cua.native_conversation import (
    NativeTurnResult,
    _record_terminal_result,
    run_native_conversation,
)
from harbor_cua.native_user_input import NativeUserInput
from harbor_cua.persistent_session import PersistentRuntimeSession

from harbor.agents.installed.base import AgentAPIError
from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.environments.lifeworld.model_delivery import audit_delivery
from harbor.environments.lifeworld.model_gateway import _controller_termination


async def test_done_fences_input_before_durable_commit_yields(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    async def commit(*args):
        entered.set()
        await release.wait()

    submit = AsyncMock()
    env = SimpleNamespace(record_agent_termination_with_message=commit)
    inbox = NativeUserInput(
        environment=env,
        session_id="session",
        submit=submit,
        path=tmp_path / "input.jsonl",
        native_message_id_factory=lambda value: value,
    )
    inbox.active.set()
    session = SimpleNamespace(inbox=inbox)
    task = asyncio.create_task(
        _record_terminal_result(
            env,
            "DONE",
            NativeTurnResult("session", "turn", "Delivered\n[DONE]"),
            session=session,
        )
    )
    await entered.wait()
    assert inbox.closed
    assert (
        await inbox.submit_message(
            {"message_id": "late", "sequence": 1, "text": "one more"}
        )
        is None
    )
    submit.assert_not_awaited()
    release.set()
    await task
    assert session._terminal_result_fenced


async def test_terminal_does_not_wait_for_a_poll_started_before_done(tmp_path):
    started = asyncio.Event()

    async def pending(cursor):
        started.set()
        await asyncio.Event().wait()

    env = SimpleNamespace(
        pending_user_messages=pending,
        acknowledge_native_user_message=AsyncMock(),
        record_agent_termination_with_message=AsyncMock(),
        record_native_session_shutdown=AsyncMock(),
    )
    session = SimpleNamespace(
        HARNESS="fixture",
        session_id="owned",
        start=AsyncMock(),
        close=AsyncMock(),
        submit=AsyncMock(),
        message_id=lambda value: value,
    )

    async def execute(text):
        session.inbox.active.set()
        await started.wait()
        return NativeTurnResult("owned", "turn", "Delivered\n[DONE]")

    session.execute_turn = execute
    result = await asyncio.wait_for(
        run_native_conversation(
            session,
            env,
            "work",
            logs_dir=tmp_path,
            turn_protocol=ExplicitTurnProtocol,
        ),
        1,
    )
    assert result.message.endswith("[DONE]")
    assert env.record_native_session_shutdown.await_args_list[0].kwargs == {
        "joined": False
    }
    assert env.record_native_session_shutdown.await_args_list[1].kwargs == {
        "joined": True
    }
    session.submit.assert_not_awaited()


async def test_cleanup_failure_preserves_original_model_error(tmp_path, monkeypatch):
    from harbor_cua import native_conversation

    first = AgentAPIError("native generation abandoned")
    monkeypatch.setattr(
        native_conversation, "_run_connected_conversation", AsyncMock(side_effect=first)
    )
    session = SimpleNamespace(
        start=AsyncMock(), close=AsyncMock(side_effect=RuntimeError("ECONNRESET"))
    )
    with pytest.raises(AgentAPIError) as caught:
        await run_native_conversation(
            session, SimpleNamespace(), "work", logs_dir=tmp_path
        )
    assert caught.value is first
    assert "ECONNRESET" in first.__notes__[0]
    assert (
        json.loads((tmp_path / "native-cleanup-failure.json").read_text())["message"]
        == "ECONNRESET"
    )


async def test_openclaw_terminal_late_echo_releases_original_input_lease(tmp_path):
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.initial = "initial"
    session._terminal_result_fenced = True
    session.identities["accepted-before-done"] = "original"
    session.texts["original"] = "original input"
    release = AsyncMock()
    session.echoes["accepted-before-done"] = ("original input", release)
    await session._accept("accepted-before-done")
    release.assert_awaited_once()
    assert "accepted-before-done" in session.accepted

    session._terminal_result_fenced = False
    session.identities["unowned"] = "unowned"
    session.texts["unowned"] = "other"
    session.echoes["unowned"] = ("other", AsyncMock())
    with pytest.raises(Exception, match="no submitting owner"):
        await session._accept("unowned")


async def test_terminal_cancellation_requires_owned_committed_and_joined_receipts(
    tmp_path,
):
    env = object.__new__(LifeWorldCuaEnvironment)
    env.session_id = "trial"
    env.trial_paths = SimpleNamespace(trial_dir=tmp_path, agent_dir=tmp_path / "agent")
    await env.record_agent_termination_with_message("DONE", "Delivered\n[DONE]")
    await env.record_native_session_shutdown("native", joined=False)
    with pytest.raises(ValueError, match="termination receipt"):
        _controller_termination("trial", tmp_path)
    await env.record_native_session_shutdown("native", joined=True)
    receipt = _controller_termination("trial", tmp_path)
    now = datetime.now(UTC).timestamp()
    row = {
        "request_id": "in-flight",
        "principal": "agent",
        "state": "cancelled",
        "delivery": "cancelled",
        "error": {"category": "client_cancelled"},
        "started_at": receipt["requested_at"] - 1,
        "finished_at": now,
        "request_sha256": "request",
    }
    assert not audit_delivery([row], controller_termination=receipt)["unresolved"]
    for change in (
        {"state": "failure"},
        {"principal": "actor:person"},
        {"finished_at": receipt["requested_at"] - 1},
    ):
        changed = row | change
        assert audit_delivery([changed], controller_termination=receipt)[
            "unresolved"
        ] == [changed]
    with pytest.raises(ValueError, match="termination receipt"):
        _controller_termination("foreign", tmp_path)
    (tmp_path / "agent" / "agent-final-message.jsonl").unlink()
    with pytest.raises(ValueError, match="delivery is missing"):
        _controller_termination("trial", tmp_path)


def test_openclaw_ordinary_cron_failure_and_readline_reset_share_explicit_semantics():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required")
    subprocess.run(
        [
            node,
            "--input-type=module",
            "-e",
            """
import assert from 'node:assert/strict';
import {PassThrough} from 'node:stream';
import readline from 'node:readline';
import {pathToFileURL} from 'node:url';
const {openClawRunCompletion,observeReadlineErrors}=await import(pathToFileURL(process.argv[1]+'/persistent_runtime_client.mjs'));
const runs=new Set(['owned']);
const complete=result=>openClawRunCompletion({type:'res',ok:true,payload:{runId:'owned',status:'ok',summary:'completed',result}},'session',runs);
const ordinary=complete({payloads:[{text:'fallback'}],meta:{livenessState:'abandoned',replayInvalid:true}});
const blocked=complete({payloads:[{text:'previous tool commentary'}],meta:{livenessState:'blocked',replayInvalid:true}});
const cron=complete({payloads:[{text:'fallback',isError:true}]});
for(const row of [ordinary,blocked,cron]) {
 assert.equal(row.params.outcome.status,'error');
 assert.equal(row.params.outcome.failure_origin,'model_output');
}
assert.equal(complete({payloads:[{text:"Agent couldn't generate a response. Please try again."}],meta:{livenessState:'completed'}}).params.outcome.status,'ok');
assert.equal(complete({payloads:[],meta:{livenessState:'completed'}}).params.outcome.status,'ok');
assert.equal(complete({payloads:[{text:'normal answer'}],meta:{livenessState:'working',replayInvalid:true,stopReason:'stop'}}).params.outcome.status,'ok');
assert.equal(openClawRunCompletion({type:'res',payload:{runId:'foreign',status:'ok',summary:'completed'}},'session',runs),undefined);
const source=new PassThrough(), observed=[];
const lines=observeReadlineErrors(readline.createInterface({input:source}),error=>observed.push(error.code));
source.destroy(Object.assign(new Error('read ECONNRESET'),{code:'ECONNRESET'}));
await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(observed,['ECONNRESET']); lines.close();
""",
            str(Path(harbor_cua.__file__).parent),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )


@pytest.mark.parametrize("deadline", [None, 1_793_707_200_000_000_000])
async def test_only_confirmed_world_deadline_bounds_synthetic_completion(
    tmp_path, monkeypatch, deadline
):
    from harbor.agents.lifeworld.adapters import LifeWorldCodex
    from harbor.models.agent.context import AgentContext
    from harbor_cua.codex_server import CuaCodexAppServer
    from harbor.agents.lifeworld.source_time import world_iso

    original = 1_793_707_229_020_000_000

    async def run(self, instruction, environment, context):
        self._native_transport = SimpleNamespace(
            exit_receipt=SimpleNamespace(world_time_ns=original)
        )
        self._native_result = NativeTurnResult("native", "turn", "Delivered\n[DONE]")

    monkeypatch.setattr(CuaCodexAppServer, "run", run)
    env = SimpleNamespace(
        execution_termination=AsyncMock(
            return_value={
                "reason": "world_deadline",
                "world_time_ns": deadline,
                "relative_ns": 122_400_000_000_000,
            }
            if deadline is not None
            else None
        )
    )
    agent = LifeWorldCodex(logs_dir=tmp_path, model_name="fixture")
    await agent.run("work", env, AgentContext())
    assert agent._episode_completion["observed_at"] == world_iso(deadline or original)
    evidence = tmp_path / "native-completion-time.json"
    if deadline is not None:
        assert json.loads(evidence.read_text())["native_exit_world_time_ns"] == original
    else:
        assert not evidence.exists()
