"""Exercise the viewer's shipped navigation without a server or browser timing."""

import shutil
import subprocess
from pathlib import Path

import pytest


SOURCE = (
    Path(__file__).resolve().parents[1] / "scripts/visualize_lifeworld_runs.py"
).read_text()


def run_javascript(tmp_path, body):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to exercise the shipped viewer JavaScript")
    script = tmp_path / "viewer.cjs"
    script.write_text("const assert=require('node:assert/strict');\n" + body)
    subprocess.run([node, str(script)], check=True, capture_output=True, timeout=10)


def test_tab_selection_precedes_refresh_and_rapid_clicks_keep_latest_view(tmp_path):
    start = SOURCE.index("function selectView(view,updateHash=false)")
    end = SOURCE.index("function tabKey(event)", start)
    run_javascript(
        tmp_path,
        """
const DETAIL_VIEWS=['trajectory','video','scoring','vm'];
const CFG={snapshot_url:'/snapshot'},viewStates=new Map();
let activeView='trajectory',lastDetailRefresh=0;
const location={hash:'#trajectory'},history={pushState:(_,__,hash)=>location.hash=hash};
const queued=[],rendered=[];
const requestAnimationFrame=fn=>queued.push(fn);
const captureViewState=()=>({view:activeView}),paintTabs=()=>{};
const renderActiveView=()=>rendered.push(activeView);
let refreshes=0;const refreshTrial=()=>refreshes++;
"""
        + SOURCE[start:end]
        + """
navigateView('video');assert.equal(activeView,'video');
assert.equal(rendered.at(-1),'video');assert.equal(refreshes,0);
navigateView('scoring');navigateView('vm');
assert.equal(activeView,'vm');assert.equal(location.hash,'#vm');
for(const fn of queued)fn();assert.equal(activeView,'vm');
assert.equal(viewStates.get('video').view,'video');
""",
    )


def test_closed_episode_bodies_load_once_on_demand(tmp_path):
    start = SOURCE.index("function loadEpisodeBody(card)")
    end = SOURCE.index("function videoView()", start)
    run_javascript(
        tmp_path,
        """
let bodyWrites=0,body='';
const T={episodes:[{idx:42,terminal:'specific observation'}]};
const epBody=ep=>{bodyWrites++;return ep.terminal};
const card={dataset:{step:'42',bodyLoaded:'false'},
 querySelector:()=>({set innerHTML(value){body=value}}),
 classList:{open:false,toggle(){this.open=!this.open},contains(){return this.open}}};
"""
        + SOURCE[start:end]
        + """
assert.equal(bodyWrites,0);toggleEpisode(card);
assert.equal(body,'specific observation');assert.equal(bodyWrites,1);
toggleEpisode(card);toggleEpisode(card);assert.equal(bodyWrites,1);
""",
    )


def test_sources_stream_early_and_switch_copy_download_without_refetch(tmp_path):
    start = SOURCE.index("let trajectoryMode='rendered'")
    end = SOURCE.index("function trajectoryView()", start)
    run_javascript(
        tmp_path,
        r"""
const CFG={raw_url:'/mounted/api/runs/preview/raw',review:{payload:null,files:[]}};
const T={viewer_id:'run-1'},activeView='trajectory';
const status={textContent:''},preview={textContent:''};
let copied='',downloaded=null,filename='',clipboardInput=null,release;
const originals={'trajectory.json':'  {"message":"原始 <script>文本</script>"}\n\n','agent.jsonl':'{"agent_id":"agent","messages":[]}\n'};
const requests=[];
const document={body:{append(el){if(el.tag==='textarea')clipboardInput=el}},
 getElementById:id=>id==='raw-preview'?preview:status,
 createElement:tag=>({tag,style:{},select(){},remove(){},click(){filename=this.download}}),
 execCommand:command=>{assert.equal(command,'copy');copied=clipboardInput.value;return true}};
Object.defineProperty(globalThis,'navigator',{value:{},configurable:true});
const isSecureContext=false;
const renderActiveView=()=>paintRawData(),e=String,fmtInt=String;
URL.createObjectURL=blob=>{downloaded=blob;return 'blob:source'};
URL.revokeObjectURL=()=>{};
const realTimeout=setTimeout;
globalThis.setTimeout=(fn,ms)=>ms===30000?0:realTimeout(fn,ms);
const gate=new Promise(resolve=>release=resolve);
globalThis.fetch=async url=>{
 requests.push(url);
 if(url===CFG.raw_url)return new Response(JSON.stringify({files:[
 {name:'trajectory.json',format:'ATIF'},{name:'agent.jsonl',format:'Raw data'}]}));
 const name=url.split('/').at(-1),text=originals[name];
 return new Response(new ReadableStream({async start(controller){
  controller.enqueue(new TextEncoder().encode(text.slice(0,8)));
  await gate;
  controller.enqueue(new TextEncoder().encode(text.slice(8)));controller.close();
 }}));
};
"""
        + SOURCE[start:end]
        + r"""
(async()=>{
 const loading=initTrajectorySources();setTrajectoryMode('atif');
 await new Promise(resolve=>realTimeout(resolve,20));
 assert.equal(preview.textContent,originals['trajectory.json'].slice(0,8));
 assert.equal(sourceCache.atif.blob,undefined); // preview precedes complete transfer
 assert.equal(sourceCache.atif.loading,true);
 setTrajectoryMode('raw');setTrajectoryMode('rendered');setTrajectoryMode('atif');
 release();await loading;
 assert.equal(preview.textContent,originals['trajectory.json']);
 for(const [mode,name] of [['atif','trajectory.json']]){
  setTrajectoryMode(mode);assert.equal(preview.textContent,originals[name]);
  await copyRawData();assert.equal(copied,originals[name]);
  downloadRawData();assert.equal(await downloaded.text(),originals[name]);
  assert.equal(filename,'run-1-'+name);
 }
 T.episodes=[{message:'normalized replacement'}];
 for(let i=0;i<3;i++){setTrajectoryMode('rendered');setTrajectoryMode('atif');setTrajectoryMode('raw');await initTrajectorySources()}
 assert.deepEqual(requests.sort(),[CFG.raw_url,CFG.raw_url+'/trajectory.json'].sort());
 assert.equal(sourceCache.atif.preview,originals['trajectory.json']);
 assert.ok(!rawControls().includes('trajectory.journal'));
 setTrajectoryMode('atif');sourceCache.atif.blob={size:3*1024**3,text(){throw Error('must not stringify a multi-GiB dump')}};
 copied='';await copyRawData();assert.equal(copied,'');assert.ok(status.textContent.includes('下载完整文件'));
})().catch(error=>{console.error(error);process.exitCode=1});
""",
    )


def test_review_subpages_use_embedded_data_without_fetching_sources(tmp_path):
    start = SOURCE.index("let trajectoryMode='rendered'")
    end = SOURCE.index("function trajectoryView()", start)
    run_javascript(
        tmp_path,
        r"""
const CFG={raw_url:'/raw',review:{payload:{samples:[{id:'sample'}]},files:[]}};
const activeView='trajectory',e=String;
let last='';
const renderActiveView=()=>{last=reviewView(trajectoryMode==='sft'?'train':'raw')};
globalThis.fetch=()=>{throw Error('tabs must not fetch')};
"""
        + SOURCE[start:end]
        + r"""
setTrajectoryMode('raw');assert(last.includes('lifetraj-native-review'));
assert(!last.includes('raw-preview'));
setTrajectoryMode('sft');assert(last.includes('data-view="train"'));
reviewState.payload=null;reviewState.state={status:'running'};
setTrajectoryMode('sft');assert(last.includes('后处理进行中'));
setTrajectoryMode('raw');assert(!last.includes('raw-preview'));
""",
    )


def test_large_dump_bounds_preview_and_downloads_without_blob_quota(tmp_path):
    start = SOURCE.index("let trajectoryMode='rendered'")
    end = SOURCE.index("function trajectoryView()", start)
    run_javascript(
        tmp_path,
        r"""
const CFG={raw_url:'/api/runs/example/raw'},T={viewer_id:'example'},activeView='trajectory';
const status={textContent:''},preview={textContent:''},buttons={};
let cancelled=false,pulls=0,href='',downloads=0;
const document={body:{append(){}},getElementById:id=>id==='raw-preview'?preview:id==='raw-status'?status:(buttons[id]??={}),
 createElement:()=>({remove(){},click(){href=this.href;downloads++}})};
const renderActiveView=()=>paintRawData(),e=String,fmtInt=String;
const requests=[];
globalThis.fetch=async url=>{
 requests.push(url);
 if(url===CFG.raw_url)return new Response(JSON.stringify({files:[{name:'trajectory.json',format:'ATIF',bytes:3*1024**3}]}));
 return new Response(new ReadableStream({pull(controller){
  pulls++;controller.enqueue(new TextEncoder().encode((pulls===1?'["':'')+'x'.repeat(65536)));
 },cancel(){cancelled=true}}));
};
URL.createObjectURL=()=>{throw Error('large source must never become a Blob URL')};
"""
        + SOURCE[start:end]
        + r"""
(async()=>{
 setTrajectoryMode('atif');await initTrajectorySources();
 assert(cancelled);assert(pulls<40);assert(sourceCache.atif.previewOnly);
 assert.equal(sourceCache.atif.blob,undefined);assert(sourceCache.atif.preview.length<=2*1024**2);
 assert(buttons['raw-copy'].disabled);assert(!buttons['raw-download'].disabled);
 for(let i=0;i<3;i++){setTrajectoryMode('rendered');setTrajectoryMode('atif');await initTrajectorySources()}
 assert.equal(requests.length,2);downloadRawData();
 assert.equal(downloads,1);assert.equal(href,CFG.raw_url+'/trajectory.json');
 await copyRawData();assert(status.textContent.includes('下载完整文件'));
})().catch(error=>{console.error(error);process.exitCode=1});
""",
    )
