"""The native replay snapshot cannot erase an observed terminal model error."""

import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1] / "harbor/native_guest"


@pytest.fixture
def correction():
    spec = importlib.util.spec_from_file_location(
        "openclaw_error_patch", ROOT / "openclaw_error_patch.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_current_error_patch_lock_rejects_changed_build_inputs(correction):
    lock = json.loads((ROOT / "sources.json").read_text())["harnesses"]["openclaw"]
    correction.load_manifest(lock)
    for key in (
        "id",
        "source_sha256",
        "patched_sha256",
        "manifest_sha256",
        "implementation_sha256",
    ):
        changed = copy.deepcopy(lock)
        changed["attempt_error"][key] = "drift"
        with pytest.raises(ValueError):
            correction.load_manifest(changed)


def test_error_correction_requires_exact_original_and_unique_projection(correction):
    original, patched = b"prefix stale suffix", b"prefix error suffix"
    manifest = {
        "source_sha256": hashlib.sha256(original).hexdigest(),
        "patched_sha256": hashlib.sha256(patched).hexdigest(),
        "replacements": [{"before": "stale", "after": "error"}],
    }
    assert correction.patch_bytes(original, manifest) == patched
    with pytest.raises(ValueError, match="exact upstream"):
        correction.patch_bytes(patched, manifest)
    manifest["replacements"][0]["before"] = "missing"
    with pytest.raises(ValueError, match="ambiguous"):
        correction.patch_bytes(original, manifest)


def test_native_attempt_projection_preserves_413_but_not_after_recovery():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for native source regression")
    changes = json.loads((ROOT / "patches/openclaw-attempt-error.json").read_text())[
        "replacements"
    ]
    # Execute the actual replacement expressions in the pinned attempt boundary.
    # The replay context contains the prior toolUse assistant, just as after the
    # SDK removed the overflow error. The error remains on its observed event.
    script = r"""
const assert = require('node:assert/strict');
function attempt(state, messagesSnapshot, original=false) {
  const subscription = { __GETTER__ };
  let lastAssistant, currentAttemptAssistant;
  const prePromptMessageCount=0;
  const findCurrentAttemptAssistantMessage=({messagesSnapshot})=>messagesSnapshot.at(-1);
  __SELECT__ messagesSnapshot, prePromptMessageCount });
  const aborted=false, promptError=undefined, formatErrorMessage=String;
  const end = { __END__ };
  return {lastAssistant,currentAttemptAssistant,end};
}
const tool={role:'assistant',stopReason:'toolUse',content:[]};
const failure={role:'assistant',stopReason:'error',errorMessage:'413 request_too_large: Request exceeds the maximum size of 16777216 bytes.'};
const state={lastAssistant:failure};
const failed=attempt(state,[tool]);
assert.equal(failed.lastAssistant,failure);
assert.equal(failed.currentAttemptAssistant,failure);
assert.equal(failed.end.success,false);
assert.equal(failed.end.error,failure.errorMessage);
// Native compaction is now selected by the existing error condition. Its
// subsequent assistant event replaces the old error, without replaying tools.
const success={role:'assistant',stopReason:'stop',content:[{type:'text',text:'Recovered'}]};
state.lastAssistant=success;
const recovered=attempt(state,[success]);
assert.equal(recovered.lastAssistant,success);
assert.equal(recovered.end.success,true);
assert.equal(recovered.end.error,undefined);
const silent={role:'assistant',stopReason:'stop',content:[]};
assert.equal(attempt({lastAssistant:silent},[silent]).end.success,true);
"""
    for marker, replacement in zip(("__GETTER__", "__SELECT__", "__END__"), changes):
        script = script.replace(marker, replacement["after"])
    subprocess.run(
        [node, "-e", script], check=True, capture_output=True, text=True, timeout=10
    )


def test_native_silent_reply_with_empty_leading_text_is_not_reasoning_only():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for native source regression")
    manifest = json.loads((ROOT / "patches/openclaw-attempt-error.json").read_text())
    script = r"""
const assert = require('node:assert/strict');
// R188 H009 attempt-003 returned this content shape. The pinned assessor
// treats signed thinking plus ANY empty text block as incomplete-text.
const assessLastAssistantMessage=()=> 'incomplete-text';
const extractAssistantVisibleText=message=>message.content.filter(b=>b.type==='text').map(b=>b.text).join('\n');
__FUNCTION__
const message={role:'assistant',stopReason:'stop',content:[
  {type:'text',text:''}, {type:'thinking',thinking:'Stay silent',thinkingSignature:''},
  {type:'text',text:'NO_REPLY'}
]};
assert.equal(isReasoningOnlyAssistantTurn(message),false);
message.content[2].text='A normal visible answer';
assert.equal(isReasoningOnlyAssistantTurn(message),false);
message.content[2].text='';
assert.equal(isReasoningOnlyAssistantTurn(message),true);
""".replace("__FUNCTION__", manifest["replacements"][3]["after"])
    subprocess.run(
        [node, "-e", script], check=True, capture_output=True, text=True, timeout=10
    )


def test_fixed_attempt_enters_real_native_compaction_and_retains_retry_bound():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for native source regression")
    manifest = json.loads((ROOT / "patches/openclaw-attempt-error.json").read_text())
    branch = (
        ROOT.parents[1] / "tests/fixtures/openclaw_overflow_branch_2026_4_15.js"
    ).read_text()
    assert hashlib.sha256(branch.split("\n", 1)[1].encode()).hexdigest() == (
        "4cd08cf65c16325f2a225a901805a4a72c5cdd12ac06771ddeaabbf0848f72c4"
    )
    script = r"""
const assert=require('node:assert/strict');
function projected(state,messagesSnapshot) {
  const subscription={__GETTER__};
  const prePromptMessageCount=0;
  const findCurrentAttemptAssistantMessage=({messagesSnapshot})=>messagesSnapshot.at(-1);
  let lastAssistant,currentAttemptAssistant;
  __SELECT__ messagesSnapshot,prePromptMessageCount });
  return lastAssistant;
}
const failure={role:'assistant',stopReason:'error',errorMessage:'413 request_too_large: Request exceeds the maximum size of 16777216 bytes.'};
const stale={role:'assistant',stopReason:'toolUse',content:[]};
async function run(recover) {
  let overflowCompactionAttempts=0,autoCompactionCount=0,toolResultTruncationAttempted=false;
  const MAX_OVERFLOW_COMPACTION_ATTEMPTS=3;
  const state={lastAssistant:failure};
  let compactCalls=0,terminal;
  const contextEngine={info:{ownsCompaction:false},compact:async request=> {
    assert.equal(request.force,true); assert.equal(request.sessionId,'same-session');
    compactCalls++;
    if (recover) state.lastAssistant={role:'assistant',stopReason:'stop',content:[]};
    return {ok:true,compacted:true};
  }};
  const params={sessionId:'same-session',sessionKey:'owned',sessionFile:'/owned/session',config:{}};
  const resolvedSessionKey='owned',provider='gateway',modelId='deepseek-flash',ctxInfo={tokens:100000};
  const log$3={warn(){},info(){},debug(){},isEnabled(){return false;}};
  const createCompactionDiagId=()=> 'fixture',extractObservedOverflowTokenCount=()=>undefined;
  const formatErrorMessage=String,isLikelyContextOverflowError=text=>text.includes('request_too_large');
  const isCompactionFailureError=()=>false,runOwnsCompactionBeforeHook=async()=>{};
  const buildEmbeddedCompactionRuntimeContext=x=>x,runContextEngineMaintenance=async()=>{};
  const runOwnsCompactionAfterHook=async()=>{},runPostCompactionSideEffects=async()=>{};
  const resolveLiveToolResultMaxChars=()=>1000,sessionLikelyHasOversizedToolResults=()=>false;
  const resolveReplayInvalidForAttempt=()=>true,buildErrorAgentMeta=()=>({});
  const resolvedWorkspace='/owned',agentDir='/owned',lastProfileId=undefined,thinkLevel='off';
  const sessionAgentId='main',started=Date.now(),sessionIdUsed='same-session',model={id:modelId};
  const usageAccumulator={},lastRunPromptUsage=undefined,lastTurnTotal=0;
  const attempt={messagesSnapshot:[stale],setTerminalLifecycleMeta:meta=>{terminal=meta;}};
  const aborted=false,promptError=undefined,attemptCompactionCount=0,preflightRecovery=undefined;
  async function nativeLoop() {
    for(let round=0;round<5;round++) {
      // The business tool already completed. Only native compaction/generation
      // is retried; no original user input or tool invocation is resubmitted.
      const sessionLastAssistant=projected(state,[stale]);
      const assistantErrorText=sessionLastAssistant.stopReason==='error' ? sessionLastAssistant.errorMessage : undefined;
      __BRANCH__
      return {recovered:true};
    }
    throw Error('unbounded native recovery');
  }
  const result=await nativeLoop();
  return {result,compactCalls,terminal};
}
(async()=>{
  const recovered=await run(true);
  assert.equal(recovered.compactCalls,1); assert.equal(recovered.result.recovered,true);
  assert.equal(recovered.terminal,undefined);
  const exhausted=await run(false);
  assert.equal(exhausted.compactCalls,3);
  assert.equal(exhausted.result.meta.error.kind,'context_overflow');
  assert.equal(exhausted.result.payloads[0].isError,true);
  assert.equal(exhausted.terminal.livenessState,'blocked');
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    script = script.replace("__GETTER__", manifest["replacements"][0]["after"])
    script = script.replace("__SELECT__", manifest["replacements"][1]["after"])
    script = script.replace("__BRANCH__", branch)
    subprocess.run(
        [node, "-e", script], check=True, capture_output=True, text=True, timeout=10
    )
