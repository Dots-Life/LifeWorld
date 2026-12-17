"""Run the pinned native Cron storage against real files and controlled races."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest


def run_storage(script, *, corrected=True):
    node = shutil.which("node")
    if not node:
        pytest.skip("native Cron storage replay requires Node")
    root = Path(__file__).parents[1]
    source = (root / "tests/fixtures/claude_native_schedule_storage.js").read_text()
    manifest = json.loads(
        (root / "harbor/native_guest/claude-background-patch.json").read_text()
    )
    if corrected:
        for replacement in manifest["replacements"]:
            source = source.replace(replacement["before"], replacement["after"])
    harness = r"""
const assert=require('node:assert/strict'), fs=require('node:fs');
const fsp=require('node:fs/promises'), path=require('node:path'), vm=require('node:vm');
const dir=fs.mkdtempSync(path.join(require('node:os').tmpdir(),'native-cron-'));
fs.mkdirSync(path.join(dir,'.claude'));
const target=path.join(dir,'.claude/scheduled_tasks.json');
const task=id=>({id,cron:'0 9 * * *',prompt:'future-'+id,createdAt:Date.now()});
const jobs=Array.from({length:9},(_,i)=>task('job'+i));
const memory=[];
const ctx={process,Date,Promise,Set,VL7:require('node:crypto'),vL7:{...fs},yw8:{...fsp},
  Ew8:path,p85:'.claude/scheduled_tasks.json',P1:()=>dir,l$:()=>fsp,
  P7:e=>e.code==='ENOENT',SH:()=>{},q4:s=>{try{return JSON.parse(s)}catch{return null}},
  CH:JSON.stringify,bE:()=>true,k:()=>{},N$:()=> 'native-session',ja:()=> 'proc-start',
  ZVH:j=>memory.push(j),u0:()=>memory,j$H:ids=>{
    let n=0;for(let i=memory.length-1;i>=0;i--)if(ids.includes(memory[i].id)){
      memory.splice(i,1);n++;
    }return n;
  }};
vm.createContext(ctx);
"""
    program = harness + "vm.runInContext(" + json.dumps(source) + ",ctx);\n"
    program += (
        "(async()=>{try{\n"
        + script
        + "\n}finally{fs.rmSync(dir,{recursive:true,force:true})}})()"
        + ".catch(e=>{console.error(e);process.exitCode=1});"
    )
    subprocess.run(
        [node, "-e", program], check=True, capture_output=True, text=True, timeout=15
    )


def test_upstream_concurrent_writes_reproduce_nine_jobs_disappearing():
    run_storage(
        r"""
fs.writeFileSync(target,JSON.stringify({tasks:jobs}));
let writes=[],ready;const opened=new Promise(r=>ready=r);
ctx.yw8.writeFile=async(file,data,encoding)=>{
  const h=await fsp.open(file,'w');let release;const gate=new Promise(r=>release=r);
  writes.push({release});if(writes.length===2)ready();
  await gate;await h.writeFile(data,encoding);await h.close();
};
const a=ctx.$sH(jobs),b=ctx.$sH(jobs.slice(0,1));
await opened;writes[0].release();await a;writes[1].release();await b;
assert.throws(()=>JSON.parse(fs.readFileSync(target,'utf8')));
assert.equal((await ctx.ESH()).length,0);
""",
        corrected=False,
    )


def test_native_parallel_create_delete_and_fire_preserve_future_jobs():
    run_storage(
        r"""
fs.writeFileSync(target,JSON.stringify({tasks:jobs}));
const pending=[];
for(let i=0;i<12;i++)pending.push(ctx.qsH('0 9 * * *','new-'+i,false,true));
pending.push(ctx.pqH(['job0','job1']),ctx.NL7(['job2','job3'],123456));
const ids=await Promise.all(pending);
const saved=JSON.parse(fs.readFileSync(target,'utf8')).tasks;
assert.equal(saved.length,19);
for(const id of ids.slice(0,12))assert(saved.some(j=>j.id===id));
assert(!saved.some(j=>j.id==='job0'||j.id==='job1'));
for(const id of ['job2','job3'])assert.equal(saved.find(j=>j.id===id).lastFiredAt,123456);
for(let i=4;i<9;i++)assert(saved.some(j=>j.id==='job'+i));
assert.deepEqual(fs.readdirSync(path.dirname(target)),['scheduled_tasks.json']);
"""
    )


def test_atomic_publication_exposes_only_complete_snapshots():
    run_storage(
        r"""
fs.writeFileSync(target,JSON.stringify({tasks:jobs}));
let writes=0;
ctx.vL7.writeFileSync=(file,data,options)=>{
  assert.notEqual(file,target);
  assert.equal(JSON.parse(fs.readFileSync(target,'utf8')).tasks.length,writes?1:9);
  writes++;return fs.writeFileSync(file,data,options);
};
await Promise.all([ctx.$sH(jobs.slice(0,1)),ctx.$sH(jobs)]);
assert.equal(writes,2);
assert.equal(JSON.parse(fs.readFileSync(target,'utf8')).tasks.length,9);
"""
    )


def test_failed_atomic_publish_preserves_previous_state_and_async_error():
    run_storage(
        r"""
fs.writeFileSync(target,JSON.stringify({tasks:jobs}));
ctx.vL7.renameSync=()=>{throw Object.assign(new Error('publish refused'),{code:'EACCES'})};
await assert.rejects(ctx.qsH('0 9 * * *','new',false,true),/publish refused/);
assert.equal(JSON.parse(fs.readFileSync(target,'utf8')).tasks.length,9);
assert.deepEqual(fs.readdirSync(path.dirname(target)),['scheduled_tasks.json']);
"""
    )


def test_session_only_jobs_keep_native_memory_lifecycle():
    run_storage(
        r"""
const id=await ctx.qsH('0 9 * * *','session-only',false,false,'teammate');
assert.equal(memory.length,1);assert.equal(memory[0].agentId,'teammate');
assert(!fs.existsSync(target));
assert.equal((await ctx.UqH()).length,1);
await ctx.pqH([id]);assert.equal(memory.length,0);assert(!fs.existsSync(target));
"""
    )


@pytest.mark.parametrize("corrected", [False, True])
def test_scheduler_refresh_reads_after_async_extra_tasks(corrected):
    """A routine lookup can admit a new job before startup refreshes PID fields."""
    root = Path(__file__).parents[1]
    manifest = json.loads(
        (root / "harbor/native_guest/claude-background-patch.json").read_text()
    )
    replacement = next(
        item
        for item in manifest["replacements"]
        if item["before"].startswith("async function b(x){let F=await ESH(A)")
    )
    prefix = replacement["after" if corrected else "before"]
    script = r"""
fs.writeFileSync(target,JSON.stringify({tasks:jobs}));
ctx.E=false;ctx.A=undefined;ctx.J=[];ctx.X=[];
ctx.M=async()=>{await ctx.qsH('0 9 * * *','arrived-during-lookup',false,true);return []};
"""
    script += "vm.runInContext(" + json.dumps(prefix + "return F;}") + ",ctx);"
    script += (
        "assert.equal((await ctx.b(true)).length," + str(10 if corrected else 9) + ");"
    )
    run_storage(script, corrected=corrected)
