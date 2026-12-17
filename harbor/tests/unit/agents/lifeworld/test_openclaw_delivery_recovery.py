"""Native read-only admission recovery and a real local delivery acknowledgement."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest
import harbor_cua
from harbor_cua.persistent_session import PersistentRuntimeSession
from harbor.models.trial.outcome import EvaluatorFaultError


def node(code):
    executable = shutil.which("node")
    if not executable:
        pytest.skip("Node is required")
    root = Path(harbor_cua.__file__).parent
    subprocess.run(
        [executable, "--input-type=module", "-e", code, str(root)],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_lost_agent_ack_reconciles_receipt_without_a_second_mutating_request():
    node("""
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {NativeGatewayRecovery}=await import(pathToFileURL(process.argv[1]+'/persistent_runtime_client.mjs'));
const {NativeGatewayResults}=await import(pathToFileURL(process.argv[1]+'/openclaw_session_plugin.mjs'));
const observer=new NativeGatewayResults('owned'), cache=new Map(), calls=[];
let recovery;
recovery=new NativeGatewayRecovery(async(method,p)=>{
 calls.push(method);
 if(method==='agent') {
   cache.set('agent:'+p.idempotencyKey,{ok:true,payload:{status:'accepted',runId:p.idempotencyKey}});
   recovery.close(4000,'tick timeout'); setTimeout(()=>recovery.hello(),1);
   throw new Error('gateway closed (4000): tick timeout');
 }
 return observer.inputStatus({...p,timeoutMs:0},cache);
},{timeoutMs:100});
recovery.hello();
assert.deepEqual(await recovery.submitAgent({sessionKey:'owned',idempotencyKey:'one',message:'do work'}),{runId:'one'});
assert.deepEqual(calls,['agent','desktop_session.input_status']);
assert.deepEqual(await observer.inputStatus({sessionKey:'owned',runId:'absent',timeoutMs:0},cache),{state:'unknown',runId:'absent'});
await assert.rejects(observer.inputStatus({sessionKey:'other',runId:'one'},cache),/invalid/);
recovery.abort(new Error('closed'));

// When the outbound agent frame is lost on disconnect (never stored in Gateway dedupe),
// input_status confirms 'unknown' and submitAgent safely resubmits with the same idempotencyKey.
const lostCalls=[], lostEvents=[];
let lostAgentCount=0, lostRecovery;
lostRecovery=new NativeGatewayRecovery(async(method,p)=>{
 lostCalls.push(method);
 if(method==='agent'){
   lostAgentCount++;
   if(lostAgentCount===1){
     lostRecovery.close(1006,''); setTimeout(()=>lostRecovery.hello(),1);
     throw new Error('gateway not connected');
   }
   assert.equal(p.idempotencyKey,'dropped-1');
   return {runId:p.idempotencyKey};
 }
 return observer.inputStatus({...p,timeoutMs:0},new Map());
},{notify:e=>lostEvents.push(e),timeoutMs:80});
lostRecovery.hello();
assert.deepEqual(await lostRecovery.submitAgent({sessionKey:'owned',idempotencyKey:'dropped-1',message:'hi'}),{runId:'dropped-1'});
assert.equal(lostAgentCount,2);
assert.ok(lostCalls.includes('desktop_session.input_status'));
assert.ok(lostEvents.some(e=>e.phase==='submission_resubmitted'&&e.runId==='dropped-1'&&e.attempt===2));
lostRecovery.abort(new Error('closed'));

let denied=0;
const permanent=new NativeGatewayRecovery(async()=>{denied++;throw new Error('authentication refused')},{timeoutMs:20});
permanent.hello(); await assert.rejects(permanent.submitAgent({}),/authentication/); assert.equal(denied,1);
permanent.abort(new Error('closed'));
""")


def test_local_channel_requires_owned_target_and_actual_controller_ack():
    node("""
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {desktopChannel}=await import(pathToFileURL(process.argv[1]+'/openclaw_session_plugin.mjs'));
const messages=[];
const channel=desktopChannel('agent:main:main',async(method,p)=>{
 assert.equal(method,'openclaw/delivery');messages.push(p);return {accepted:true,delivery_id:p.delivery_id};
});
assert.deepEqual(channel.outbound.resolveTarget({to:'agent:main:main'}),{ok:true,to:'agent:main:main'});
assert.equal(channel.outbound.resolveTarget({to:'external'}).ok,false);
assert.equal(channel.config.resolveDefaultTo(),'agent:main:main');
const config={channels:{'desktop-session':{enabled:true,accounts:{default:{enabled:true}}}}};
assert.equal(channel.config.isConfigured(channel.config.resolveAccount(config)),true);
assert.equal(channel.config.isConfigured(channel.config.resolveAccount(config,'external')),false);
assert.equal(channel.config.isConfigured(channel.config.resolveAccount({channels:{'desktop-session':{enabled:true}}})),false);
config.channels['desktop-session'].accounts.default.enabled=false;
assert.equal(channel.config.isConfigured(channel.config.resolveAccount(config)),false);
await channel.outbound.sendPayload({to:'agent:main:main',payload:{text:'Done\\n[DONE]',mediaUrls:['attachment.png']}});
assert.deepEqual(messages[0].payload,{text:'Done\\n[DONE]',mediaUrls:['attachment.png']});
await assert.rejects(channel.outbound.sendText({to:'other',text:'leak'}),/outside/);
const missing=desktopChannel('agent:main:main',async()=>({accepted:false}));
await assert.rejects(missing.outbound.sendText({to:'agent:main:main',text:'x'}),/not accepted/);
assert.equal(messages.length,1);
""")


async def test_controller_persists_delivery_without_injecting_agent_input(tmp_path):
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.input_logs_dir = tmp_path
    params = {
        "session_id": session.session_id,
        "delivery_id": "delivery-1",
        "payload": {"text": "Delivered\n[DONE]"},
    }
    assert await session._question("delivery", params) == {
        "delivery_id": "delivery-1",
        "accepted": True,
    }
    assert (
        json.loads((tmp_path / "native-channel-deliveries.jsonl").read_text())[
            "payload"
        ]
        == params["payload"]
    )
    assert not session.completed_turns
    session.openclaw_ends.add("run")
    session.openclaw_outputs["run"] = "Delivered\n[DONE]"
    with pytest.raises(EvaluatorFaultError) as failure:
        session._raise_openclaw_failure(
            "run",
            {
                "status": "error",
                "error": "delivery rejected",
                "result": {"cron": {"deliveryStatus": "not-delivered"}},
            },
        )
    assert failure.value.failure.code == "openclaw_cron_delivery_failed"
