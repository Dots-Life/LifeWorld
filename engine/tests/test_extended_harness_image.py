"""The new runtimes admit a complete, immutable npm graph before publication."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
BUILD = ROOT / "harbor/native_guest"


@pytest.mark.parametrize("harness", ["openclaw", "dsh"])
def test_extended_runtime_dependency_closure_and_guest_clients_are_locked(harness):
    sources = json.loads((BUILD / "sources.json").read_text())["harnesses"]
    recipe = BUILD / "node_harnesses" / harness
    for filename, key in [
        ("package.json", "package_sha256"),
        ("package-lock.json", "lock_sha256"),
    ]:
        assert (
            hashlib.sha256((recipe / filename).read_bytes()).hexdigest()
            == sources[harness][key]
        )
    lock = json.loads((recipe / "package-lock.json").read_text())
    assert lock["lockfileVersion"] == 3
    for name, package in lock["packages"].items():
        if not name:
            continue
        if harness == "openclaw" and name == "node_modules/libsignal":
            # OpenClaw's unused WhatsApp dependency is pinned by its Git object.
            assert (
                package["resolved"]
                == "git+ssh://git@github.com/whiskeysockets/libsignal-node.git#bcea72df9ec34d9d9140ab30619cf479c7c144c7"
            )
        else:
            assert package["resolved"].startswith("https://registry.npmjs.org/"), name
            assert package["integrity"].startswith("sha512-"), name
        assert not package.get("link"), name
        if name.split("node_modules/")[-1].startswith("@deepseek-ai/dsh-"):
            assert package["version"] == sources["dsh"]["version"], name
    if harness == "openclaw":
        observer = sources[harness]["broadcast_observer"]
        assert (
            hashlib.sha256(
                (BUILD / "openclaw_broadcast_observer.py").read_bytes()
            ).hexdigest()
            == observer["implementation_sha256"]
        )
        assert (
            hashlib.sha256(
                (BUILD / "patches/openclaw-broadcast-observer.json").read_bytes()
            ).hexdigest()
            == observer["manifest_sha256"]
        )
        correction = sources[harness]["correction"]
        assert (
            hashlib.sha256((BUILD / "openclaw_cron_patch.py").read_bytes()).hexdigest()
            == correction["implementation_sha256"]
        )
        assert (
            hashlib.sha256(
                (BUILD / "patches/openclaw-targeted-cron.json").read_bytes()
            ).hexdigest()
            == correction["manifest_sha256"]
        )


def test_cron_build_correction_rejects_source_drift_and_ambiguous_matches():
    spec = importlib.util.spec_from_file_location(
        "locked_cron_patch", BUILD / "openclaw_cron_patch.py"
    )
    patch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(patch)
    source = b"old guard\nold guard\n"
    manifest = {
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "patched_sha256": "unused",
        "replacements": [{"before": "old guard", "after": "new guard"}],
    }
    with pytest.raises(ValueError, match="exact original source"):
        patch.patch_bytes(source + b"changed", manifest)
    with pytest.raises(ValueError, match="ambiguous"):
        patch.patch_bytes(source, manifest)


def test_native_cron_completion_waits_for_outer_reply_after_inner_retries():
    import shutil
    import subprocess
    import harbor_cua

    node = shutil.which("node")
    assert node is not None
    plugin = Path(harbor_cua.__file__).parent / "openclaw_session_plugin.mjs"
    manifest = json.loads((BUILD / "patches/openclaw-targeted-cron.json").read_bytes())
    helper = next(
        r["after"]
        for r in manifest["replacements"]
        if r["before"] == "async function runHeartbeatOnce(opts) {"
    )
    helper = helper.removesuffix("async function runHeartbeatOnce(opts) {")
    code = (
        helper
        + r"""
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {NativeGatewayResults} = await import(pathToFileURL(process.argv[1]));
const results = new NativeGatewayResults('owned');
globalThis[Symbol.for('harbor.openclaw.nativeCronReplyObserver')] = event => results.captureCron(event);
const dedupe = new Map();
let release, innerRuns = 0, started = 0;
const nativeAnswer = [{text:'final actual reply'}];
const operation = observeNativeCronReply({SessionKey:'owned'}, {onAgentRunStart:()=>started++}, async opts=>{
  opts.onAgentRunStart('cron');
  innerRuns++;
  // An inner attempt ends, then the native fallback loop reuses its run ID.
  dedupe.set('chat:cron',{ok:true,payload:{runId:'cron',status:'ok',summary:'inner ended'}});
  await new Promise(resolve=>{release=resolve;});
  innerRuns++;
  return nativeAnswer;
});
assert.equal(started,1);
assert.equal(innerRuns,1);
assert.equal((await results.query({runId:'cron',sessionKey:'owned',timeoutMs:0},dedupe)).state,'pending');
release();
assert.equal(await operation,nativeAnswer); // Preserve the native return object.
const completed=await results.query({runId:'cron',sessionKey:'owned',timeoutMs:0},dedupe);
assert.equal(innerRuns,2);
assert.equal(completed.entry.source,'native_cron_reply');
assert.deepEqual(completed.entry.payload.result.payloads,nativeAnswer);
assert.equal(completed.entry.payload.status,'ok');
const originalError=new Error('native outer failure');
await assert.rejects(observeNativeCronReply({SessionKey:'owned'}, {}, async opts=>{
  opts.onAgentRunStart('failed');throw originalError;
}),error=>error===originalError);
const failed=await results.query({runId:'failed',sessionKey:'owned',timeoutMs:0},dedupe);
assert.equal(failed.entry.payload.status,'error');
assert.equal(failed.entry.payload.error,originalError.message);
assert.equal(globalThis[Symbol.for('harbor.openclaw.nativeCronReplyObserverFailure')],undefined);
"""
    )
    subprocess.run(
        [node, "--input-type=module", "-e", code, str(plugin)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
