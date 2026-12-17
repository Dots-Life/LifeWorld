import json

import pytest

from tests.test_trajectory_theme import run_js
from tests.test_visualize_lifeworld_runs import VISUALIZER


@pytest.mark.parametrize(
    "extra,complete",
    [({}, False), ({"run_complete": False}, False), ({"run_complete": True}, True)],
)
def test_assistant_prose_requires_explicit_completion(tmp_path, extra, complete):
    trajectory = tmp_path / "trajectory.json"
    trajectory.write_text(
        json.dumps(
            {"steps": [{"source": "agent", "message": "Working"}], "extra": extra}
        )
    )
    assert VISUALIZER._load_atif_episodes(trajectory)[0]["task_complete"] is complete


def test_platform_snapshot_enables_live_detail_without_enabling_index_reload():
    config = {"watch": False, "snapshot_url": "/mounted/api/runs/preview-live/snapshot"}
    page = VISUALIZER.generate_detail({"name": "live", "episodes": []}, config)
    assert '"watch": true' in page
    assert config["watch"] is False


@pytest.mark.parametrize(
    "snapshot_url,expected",
    [
        (
            "/mounted/api/runs/preview-live/snapshot",
            "/mounted/api/runs/preview-live/snapshot",
        ),
        (None, "/trajectories/lwtrial_live.json"),
    ],
)
def test_refresh_uses_owning_endpoint_preserves_view_and_stops_after_final(
    snapshot_url, expected
):
    script = VISUALIZER.DETAIL_TEMPLATE
    refresh = script[
        script.index("let liveDetailFingerprint=") : script.index(
            "window.onLiveTick="
        )
    ]
    refresh = (
        refresh[: refresh.index("function paintHeader()")]
        + refresh[refresh.index("async function refreshTrial()") :]
    )
    run_js(
        r"""
const assert=require('node:assert/strict');
const CFG={snapshot_url:SNAPSHOT};
let T={viewer_id:'live',status:'running',recording:{live_src:'keep'}};
const location={href:'https://fixture.test/trajectories/lwtrial_live.html'};
const stamp={textContent:''},button={style:{}};
const document={getElementById:id=>id==='stamp'?stamp:button};
const viewStates=new Map(),activeView='trajectory';
const captureViewState=()=>({scroll:42}),paintHeader=()=>{},sidebar=()=>{},paintTabs=()=>{};
let rendered=0,stopped=0,requests=0,fail=false,detailRevision=0,lastDetailRefresh=0;
const renderActiveView=state=>{assert.equal(state.scroll,42);rendered++};
const stopLive=()=>stopped++;
const fresh={viewer_id:'live',status:'error',recording:{},episodes:[{plan:'Visible'}]};
const fetch=async(url,options)=>{
  requests++;assert.equal(url.pathname,EXPECTED);assert.ok(url.searchParams.has('v'));
  assert.equal(options.cache,'no-store');
  return {ok:!fail,status:503,json:async()=>structuredClone(fresh)};
};
""".replace("SNAPSHOT", json.dumps(snapshot_url)).replace(
            "EXPECTED", json.dumps(expected)
        )
        + refresh
        + r"""
(async()=>{
  await Promise.all([refreshTrial(),refreshTrial()]);
  assert.equal(requests,1);assert.equal(rendered,1);assert.equal(stopped,1);
  assert.equal(T.recording.live_src,'keep');assert.equal(button.style.display,'none');
  assert.deepEqual(viewStates.get(activeView),{scroll:42});
  fail=true;await refreshTrial();assert.match(stamp.textContent,/503/);
  fail=false;await refreshTrial();assert.equal(requests,3);assert.equal(rendered,1);
})().catch(error=>{console.error(error);process.exitCode=1});
"""
    )


def test_live_timer_polls_platform_snapshot_without_standalone_api():
    run_js(
        r"""
const assert=require('node:assert/strict');
const CFG={watch:true,standalone_api:false};
let tick=null,delay=null,stopped=0;
const setInterval=(callback,interval)=>{tick=callback;delay=interval;return 1};
const clearInterval=()=>stopped++,clearTimeout=()=>{};
let refreshed=0;
const window={onStaticLiveTick:()=>refreshed++};
"""
        + VISUALIZER._LIVE_JS
        + r"""
startLive(0,10);assert.equal(delay,10000);tick();assert.equal(refreshed,1);
stopLive();assert.equal(stopped,1);setAuto(false);tick=null;
startLive(0,10);assert.equal(tick,null);
"""
    )
