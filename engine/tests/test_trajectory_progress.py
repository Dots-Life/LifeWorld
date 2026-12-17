"""Presentation groups preserve source identities and never replace source files."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path

from tests.test_visualize_interaction import run_javascript
from tests.test_visualize_lifeworld_runs import VISUALIZER

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("progress_subject", ROOT / "scripts/trajectory_progress.py")
PROGRESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROGRESS)


def step(i, message="", *, source="agent", call=None, returned=False, error=False, extra=None):
    value = dict(step_id=i, source=source, message=message, timestamp="2026-10-15T09:00:00+08:00",
                 extra={"time_basis":"world", "native_source_id":str(i), **(extra or {})})
    if call:
        value["tool_calls"] = [dict(tool_call_id="c"+str(i), function_name=call, arguments={"value":i})]
    if returned:
        value["observation"] = {"results":[{"source_call_id":"c"+str(i),"content":""}]}
    if error:
        value["extra"]["tool_result_is_error"] = True
    return value


def test_message_error_and_question_boundaries_preserve_all_calls(tmp_path):
    data = {"steps":[step(1,"请整理资料",source="user"),step(2,"我先核对日期"),
                     step(3,call="browser.open",returned=True),step(4,call="browser.read",returned=True),
                     step(5,call="browser.click",returned=True,error=True),step(6,"需要确认出发日期"),
                     step(7,call="AskUserQuestion"),step(8,call="shell")],"extra":{"run_complete":False}}
    before=deepcopy(data)
    result=PROGRESS.build_progress(data,tmp_path)
    assert data==before
    assert result["derived"] and result["reversible"] is False
    assert [r["kind"] for r in result["items"]]==["user","assistant","activity","activity","assistant","activity","activity"]
    groups=[r for r in result["items"] if r["kind"]=="activity"]
    assert [t["call_id"] for g in groups for t in g["tools"]]==["c3","c4","c5","c7","c8"]
    assert groups[0]["counts"]==dict(returned=2,error=0,pending=0)  # Empty output is still a real return.
    assert groups[1]["counts"]["error"]==1
    assert groups[-1]["counts"]["pending"]==1
    assert result["items"][1]["phase"] is None


def test_streaming_append_keeps_group_key_and_missing_results_are_not_success(tmp_path):
    first=PROGRESS.build_progress({"steps":[step(1,call="shell")]},tmp_path)
    second=PROGRESS.build_progress({"steps":[step(1,call="shell",returned=True),step(2,call="shell")]},tmp_path)
    assert first["items"][0]["key"]==second["items"][0]["key"]
    assert second["items"][0]["counts"]==dict(returned=1,error=0,pending=1)
    assert not second["run_complete"]


def test_native_metadata_is_read_only_deduplicated_and_not_a_completion_signal(tmp_path):
    def event(i,call,thought="同一轮的行动说明"):
        return {"method":"event","params":{"event":{"kind":"ActionEvent","id":i,"tool_call_id":call,
            "llm_response_id":"response-1","summary":"核对文件日期","thought":[{"type":"text","text":thought}]}}}
    path=tmp_path/"native-events.jsonl"
    raw=(json.dumps(event("e1","c1"))+"\n"+json.dumps(event("e2","c2"))+"\n"+'{"unfinished":').encode()
    path.write_bytes(raw)
    source={"agent":{"name":"openhands-sdk"},"steps":[step(1,call="read"),step(2,call="read",returned=True)]}
    result=PROGRESS.build_progress(source,tmp_path)
    assert path.read_bytes()==raw
    assert [r["kind"] for r in result["items"]]==["activity"]
    assert result["native_thought_count"]==2
    assert result["items"][0]["tools"][0]["thought"]=="同一轮的行动说明"
    assert result["native_summary_count"]==2
    assert result["items"][-1]["counts"]["pending"]==1
    assert any("末行" in w for w in result["warnings"])
    assert "summary" not in source["steps"][0]


def test_conflicting_native_identity_is_not_attached(tmp_path):
    rows=[{"method":"event","params":{"event":{"kind":"ActionEvent","id":identity,"tool_call_id":"c1","summary":identity}}} for identity in ["one","two"]]
    (tmp_path/"native-events.jsonl").write_text("".join(json.dumps(row)+"\n" for row in rows))
    data=PROGRESS.build_progress({"agent":{"name":"openhands-sdk"},"steps":[step(1,call="read")]},tmp_path)
    assert data["native_summary_count"]==0
    assert any("冲突" in w for w in data["warnings"])


def test_truncation_and_invalid_identities_are_explicit(tmp_path):
    data=PROGRESS.build_progress({"steps":[step(1,"x"*(PROGRESS.MAX_TEXT_CHARS+10))]},tmp_path)
    assert data["items"][0]["truncated"]
    assert data["items"][0]["characters"]==PROGRESS.MAX_TEXT_CHARS+10
    assert data["warnings"]
    assert not PROGRESS.build_progress({"steps":[step(1),step(1)]},tmp_path)["available"]


def test_tool_error_uses_original_excerpt_and_marks_truncation(tmp_path):
    row=step(1,call="shell",returned=True,error=True)
    text="Connection failed\n"+"x"*1000
    row["observation"]["results"][0]["content"]=text
    data=PROGRESS.build_progress({"steps":[row]},tmp_path)
    tool=data["items"][0]["tools"][0]
    assert tool["error_excerpt"]==text[:800]
    assert tool["error_excerpt_truncated"]
    assert row["observation"]["results"][0]["content"]==text


def test_subconversation_and_turn_changes_end_groups(tmp_path):
    data=PROGRESS.build_progress({"steps":[step(1,call="read",extra={"parent_tool_use_id":"parent-a"}),step(2,call="read",extra={"parent_tool_use_id":"parent-b"})]},tmp_path)
    assert len(data["items"])==2


def test_image_only_user_message_is_a_visible_boundary(tmp_path):
    data=PROGRESS.build_progress({"steps":[step(1,call="shell"),
        step(2,[{"type":"image","source":{"path":"image.png"}}],source="user"),
        step(3,call="shell")]},tmp_path)
    assert [r["kind"] for r in data["items"]]==["activity","user","activity"]
    assert data["items"][1]["attachments"]==1
    assert data["items"][1]["text"]==""


def test_progress_fields_do_not_enter_index_and_source_export_stays_separate():
    trial={"name":"sample","progress":{"available":True,"items":[]},"episodes":[]}
    assert "progress" not in VISUALIZER._summarize_tree({"_trials":[trial]})["_trials"][0]
    page=VISUALIZER.generate_detail(trial,{"raw_url":"/raw"})
    assert "__PROGRESS_" not in page
    assert "关键进展" in page
    assert ".progress-activity.has-error{" in page
    assert ".progress-tool.error .progress-tool-state{color:var(--lw-danger,var(--red))}" in page
    assert "ATIF" in page and "Raw data" in page
    # Removed: the projection export, the source bar and the 桌面/命令/SFT tabs.
    for removed in ("key-progress.projection.json", "有损阅读投影", "ATIF · trajectory.json",
                    "['desktop','桌面操作']", "['sft','SFT']", "life-traj 原始消息"):
        assert removed not in page
    assert "let trajectoryMode='rendered'" in page


def test_group_controls_lazy_load_preserve_manual_choice_and_escape_ids(tmp_path):
    code=(ROOT/"scripts/trajectory_progress.js").read_text()
    run_javascript(tmp_path, r"""
const e=value=>String(value??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
const fmtInt=String,fmtWorldTime=String;
const item={kind:'activity',key:"activity:one' onclick='bad",tools:[{call_id:'c1',source_step_id:7,name:'shell',category:'命令执行',status:'returned'}],counts:{returned:1,error:0,pending:0},categories:['命令执行'],first_step_id:7,last_step_id:7};
let T={status:'running',progress:{available:true,items:[item]}};
"""+code+r"""
assert.ok(!progressActivity(item).includes('onclick=\'bad'));
assert.ok(progressActivity(item).includes('&#39;'));
assert.ok(!progressActivity(item).includes('progress-identity'));
const body={hidden:true,innerHTML:''},arrow={textContent:''};
const card={dataset:{progressKey:item.key,progressLoaded:'false'},querySelector:()=>body};
const button={state:'false',closest:()=>card,getAttribute(){return this.state},setAttribute(_,v){this.state=v},querySelector:()=>arrow};
toggleProgressGroup(button);assert.equal(body.hidden,false);assert.ok(body.innerHTML.includes('查看源步骤'));
assert.ok(progressActivity(item).includes('progress-identity'));
toggleProgressGroup(button);assert.equal(body.hidden,true);assert.ok(!progressActivity(item).includes('progress-identity'));
const bad={...item,key:'bad',counts:{returned:0,error:1,pending:0}};
assert.equal(progressGroupOpen(bad),false);
assert.ok(progressActivity(bad).includes('progress-activity has-error'));
assert.ok(!progressActivity(bad).includes("data-progress-loaded='true'"));
assert.ok(!keyProgressView().includes('有损阅读投影'));
assert.ok(!keyProgressView().includes('progress-statistics'));
assert.ok(!keyProgressView().includes('条源步骤'));
assert.ok(keyProgressView().includes('progress-timeline'));
""")


def test_progress_groups_start_collapsed_and_trajectory_has_no_runtime_banner(tmp_path):
    progress = (ROOT / "scripts/trajectory_progress.js").read_text()
    display = (ROOT / "scripts/trajectory_display.js").read_text()
    run_javascript(tmp_path, r"""
const e=value=>String(value??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
const fmtInt=String,fmtWorldTime=String;
const item=(key,category,status)=>({kind:'activity',key,tools:[{call_id:key,source_step_id:1,name:'tool',category,status}],counts:{returned:status==='returned'?1:0,error:status==='error'?1:0,pending:0},categories:[category],first_step_id:1,last_step_id:1});
let T={status:'running',progress:{available:true,items:[item('normal','命令执行','returned'),item('error','命令执行','error'),item('desktop','桌面','error')]},episodes:[{idx:0,task_complete:false},{idx:1,task_complete:true}],n_tool_calls:3};
let trajectoryMode='progress';
const CFG={},viewHeading=()=>'',rawControls=()=>'',trajectoryMetricsBlock=()=>'',interactionBadges=()=>'',receiptClock=()=>'',cmdSummary=()=>'';
const runtimeEvidenceBlock=()=>'<section class="runtime-summary">banner</section>';
const epBody=()=>{throw Error('Collapsed episodes must not eagerly render their bodies')};
""" + progress + display + r"""
const progressHtml=trajectoryView();
assert.ok(!progressHtml.includes("aria-expanded='true'"));
assert.ok(!progressHtml.includes("data-progress-loaded='true'"));
assert.equal(progressOpenGroups.size,0);
// Every activity, ordinary desktop/command ones included, is in 关键进展.
assert.equal((progressHtml.match(/data-progress-key=/g)||[]).length,3);
assert.ok(!progressHtml.includes('runtime-summary'));
trajectoryMode='rendered';
const rendered=trajectoryView();
assert.ok(!rendered.includes('runtime-summary'));
assert.ok(!rendered.includes('ep-card open'));
assert.equal((rendered.match(/data-body-loaded="false"/g)||[]).length,2);
progressOpenGroups.add('error');
trajectoryMode='progress';
assert.ok(trajectoryView().includes("data-progress-key='error' data-progress-loaded='true'"));
assert.ok(!trajectoryView().includes("data-progress-key='normal' data-progress-loaded='true'"));
trajectoryMode='raw';
assert.ok(trajectoryView().includes('id="raw-data-panel"'));
""")
