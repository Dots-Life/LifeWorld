"""The native shell owns its foreground exit, not detached descendants' pipes."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.fixture
def correction():
    path = Path(__file__).parents[1] / "harbor/native_guest/opencode_process_patch.py"
    spec = importlib.util.spec_from_file_location("opencode_process_patch", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_locked_opencode_correction_rejects_drift(correction):
    root = Path(__file__).parents[1] / "harbor/native_guest"
    source = json.loads((root / "sources.json").read_text())["harnesses"]["opencode"]
    correction.load_pinned_manifest(source)
    for key in (
        "id",
        "implementation_sha256",
        "manifest_sha256",
        "patched_binary_sha256",
    ):
        changed = copy.deepcopy(source)
        changed["correction"][key] = "drift"
        with pytest.raises(ValueError):
            correction.load_pinned_manifest(changed)


def test_correction_requires_exact_input_and_equal_length(correction):
    before, after = b"prefix OLD suffix", b"prefix NEW suffix"
    manifest = {
        "schema_id": "lifeworld.native_opencode_correction",
        "engine_version": "lifeworld-v2.7",
        "id": "fixture",
        "upstream_version": "fixture",
        "upstream_binary_sha256": hashlib.sha256(before).hexdigest(),
        "patched_binary_sha256": hashlib.sha256(after).hexdigest(),
        "replacements": [{"before": "OLD", "after": "NEW", "count": 1}],
    }
    result, receipt = correction.apply_patch_bytes(before, manifest)
    assert result == after
    assert correction.apply_patch_bytes(result, manifest) == (result, receipt)
    with pytest.raises(ValueError):
        correction.apply_patch_bytes(before + b"drift", manifest)
    manifest["replacements"][0]["after"] = "different length"
    with pytest.raises(ValueError):
        correction.apply_patch_bytes(before, manifest)


def test_real_process_exit_does_not_wait_for_inherited_pipe(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("requires Node")
    manifest = json.loads(
        (
            Path(__file__).parents[1]
            / "harbor/native_guest/opencode-process-patch.json"
        ).read_text()
    )
    # Execute the exact patched vendor spawner with only its Effect helpers
    # replaced. The detached child holds stdout until explicitly released.
    script = r"""
const {spawn} = require('node:child_process');
const fs = require('node:fs');
const assert = require('node:assert/strict');
let I, child, output='';
const aU = f => f, s4 = () => ({}), I9 = {default(...args) {child=spawn(...args); return child;}},
      A1 = x => x, h1 = (...x) => x, i4 = x => x, $1 = x => x, L1 = x => x;
let settle;
const exited = new Promise(resolve => settle=resolve), l4 = (_, value) => settle(value);
__SPAWNER__;
const release=process.argv[1], done=process.argv[2];
const descendant='while [ ! -e '+release+' ]; do sleep .05; done; echo survived > '+done;
I({command:'/bin/bash',args:['-c','setsid -f /bin/bash -c '+JSON.stringify(descendant)+'; echo foreground; exit 7']},
  {stdio:['ignore','pipe','pipe']})(() => {});
child.stdout.on('data', data => output+=data);
let closed=false; child.on('close', () => closed=true);
(async () => {
  try {
    const code = await Promise.race([exited, new Promise((_,reject) => setTimeout(() => reject(Error('inherited pipe blocked exit')),2000))]);
    assert.equal(code[0],7); assert.equal(closed,false); assert.match(output,/foreground/);
  } finally {fs.writeFileSync(release,'release');}
  await new Promise((resolve,reject) => {
    const timer=setTimeout(() => reject(Error('descendant failed')),2000);
    const poll=setInterval(() => {if(fs.existsSync(done)){clearInterval(poll);clearTimeout(timer);resolve();}},10);
  });
  assert.equal(fs.readFileSync(done,'utf8').trim(),'survived');
})().catch(error => {console.error(error);process.exitCode=1;});
""".replace("__SPAWNER__", manifest["replacements"][0]["after"])
    result = subprocess.run(
        [node, "-e", script, str(tmp_path / "release"), str(tmp_path / "done")],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
