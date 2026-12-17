"""The pages of the local platform (HTML + page scripts, bilingual EN/ZH)."""

from __future__ import annotations

from html import escape

from .i18n import t
from .shell import page

# ---------------------------------------------------------------- unified workspace (Experiments & Runs)

RUNS_STYLE = r"""
.head-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.kpi-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:20px}
@media(max-width:960px){.kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
.kpi{background:var(--lw-surface);border:1px solid var(--lw-border);border-radius:12px;padding:15px 18px;box-shadow:var(--lw-shadow);display:flex;flex-direction:column;gap:4px;text-decoration:none;color:inherit;transition:border-color .15s,transform .15s}
a.kpi:hover{border-color:var(--lw-accent);transform:translateY(-1px)}
.kpi-label{font-size:12px;color:var(--lw-muted);font-weight:600;display:flex;align-items:center;gap:7px}
.kpi-val{font-size:26px;font-weight:750;letter-spacing:-.5px;font-variant-numeric:tabular-nums;line-height:1.15}
.kpi-sub{font-size:12px;color:var(--lw-muted);line-height:1.45}
.kpi.warn{border-color:var(--lw-warning-border);background:var(--lw-warning-bg)}
.kpi.warn .kpi-val,.kpi.warn .kpi-sub{color:var(--lw-warning)}
.pulse-dot{width:8px;height:8px;border-radius:50%;background:var(--lw-accent);display:inline-block;box-shadow:0 0 0 3px var(--lw-accent-soft);animation:lw-pulse 1.8s infinite}
@keyframes lw-pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.55;transform:scale(.85)}}

/* Collapsible New Experiment drawer */
#submitPanel{margin-bottom:22px;display:none}
#submitPanel.open{display:block}
.xs-layout{display:grid;grid-template-columns:minmax(0,1fr) 310px;gap:18px;align-items:start}
@media(max-width:1050px){.xs-layout{grid-template-columns:1fr}}
.sub-card{border-top-color:var(--lw-task)}
.sub-sec{padding-top:16px;margin-top:16px;border-top:1px solid var(--lw-border)}
.sub-sec:first-child{padding-top:0;margin-top:0;border-top:0}
.sub-sec h3{display:flex;align-items:center;gap:9px;font-size:15px;margin:0 0 4px}
.sub-sec .num{display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:6px;font-size:12px;font-weight:700;background:var(--lw-accent-soft);color:var(--lw-accent-strong)}
.sub-sec .lead{color:var(--lw-muted);font-size:12px;margin:0 0 12px;line-height:1.6}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:13px 18px}
@media(max-width:720px){.grid{grid-template-columns:1fr}}
.full{grid-column:1/-1}
.field{display:flex;flex-direction:column;gap:5px;font-size:13px;font-weight:600}
.field small{color:var(--lw-muted);font-weight:400;font-size:11.5px;line-height:1.5}
.chips{display:flex;flex-wrap:wrap;gap:7px}
.chip-opt{display:inline-flex;flex-direction:row;align-items:center;gap:6px;padding:6px 12px;border:1px solid var(--lw-border);border-radius:999px;background:var(--lw-surface-muted);font-size:12.5px;font-weight:500;cursor:pointer}
.chip-opt input{accent-color:var(--lw-primary);margin:0}
.chip-opt:has(input:checked){border-color:var(--lw-accent);background:var(--lw-accent-soft);color:var(--lw-accent-strong)}
.key-dot{width:7px;height:7px;border-radius:50%;display:inline-block;flex:none}
.key-dot.ok{background:var(--lw-success)}.key-dot.bad{background:var(--lw-danger)}
.seg{display:inline-flex;padding:3px;border:1px solid var(--lw-border);border-radius:9px;background:var(--lw-surface-muted);gap:3px;width:fit-content}
.seg label{display:flex;align-items:center;padding:5px 13px;border-radius:7px;font-size:12.5px;font-weight:550;color:var(--lw-muted);cursor:pointer}
.seg input{position:absolute;opacity:0;pointer-events:none}
.seg label:has(input:checked){background:var(--lw-surface);color:var(--lw-text);box-shadow:0 1px 4px #1b2b2014;border:1px solid var(--lw-border)}
.seg label:has(input:disabled){opacity:.45;cursor:not-allowed}
.task-tools{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px}
.task-tools input{flex:1;min-width:160px;padding:6px 10px;font-size:12.5px}
#tasks{border:1px solid var(--lw-border);border-radius:9px;background:var(--lw-code-bg);padding:10px 12px;font-size:12.5px;line-height:1.75;color:var(--lw-muted);max-height:230px;overflow:auto}
#tasks .taskgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(235px,1fr));gap:2px 14px}
#tasks label{display:flex;align-items:center;gap:7px;color:var(--lw-text);cursor:pointer}
#tasks .pill{display:inline-block;font:11.5px/1.6 ui-monospace,Menlo,monospace;color:var(--lw-text);background:var(--lw-surface);border:1px solid var(--lw-border);border-radius:5px;padding:0 6px;margin:0 4px 5px 0}
.side{position:sticky;top:calc(var(--lw-topbar-height,78px) + 16px)}
.big{font-size:38px;font-weight:750;letter-spacing:-1.2px;line-height:1;margin:10px 0 6px;color:var(--lw-accent-strong);font-variant-numeric:tabular-nums}
.formula{color:var(--lw-muted);font-size:12.5px;line-height:1.6}
.facts{margin:12px 0 16px;padding:10px 0 0;border-top:1px solid var(--lw-border);display:grid;grid-template-columns:max-content minmax(0,1fr);gap:5px 12px;font-size:12.5px}
.facts dt{color:var(--lw-muted)}.facts dd{margin:0;word-break:break-word}
.actions{display:flex;flex-direction:column;gap:8px}
.callout{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:11px 14px;border-radius:10px;border:1px solid var(--lw-warning-border);background:var(--lw-warning-bg);color:var(--lw-warning);font-size:13px;margin-bottom:14px}
.callout.danger{border-color:var(--lw-danger-border);background:var(--lw-danger-bg);color:var(--lw-danger)}
.callout a{color:inherit;font-weight:650;white-space:nowrap}

/* Mode tabs */
.ws-tabs{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:16px}
.tab-pills{display:inline-flex;gap:4px;padding:4px;border:1px solid var(--lw-border);border-radius:10px;background:var(--lw-surface-muted)}
.lp .tab-pills button{background:transparent;color:var(--lw-muted);border:1px solid transparent;box-shadow:none;padding:7px 14px;border-radius:7px;font-size:13px;font-weight:600;display:inline-flex;align-items:center;gap:7px}
.lp .tab-pills button:hover{color:var(--lw-text);background:var(--lw-surface)}
.lp .tab-pills button.active{background:var(--lw-surface);color:var(--lw-text);border-color:var(--lw-border);box-shadow:0 1px 4px #1b2b2012}
.tab-count{font-size:11px;padding:1px 7px;border-radius:999px;background:var(--lw-surface-muted);color:var(--lw-muted);font-variant-numeric:tabular-nums}
.lp .tab-pills button.active .tab-count{background:var(--lw-accent-soft);color:var(--lw-accent-strong)}

/* Master-Detail Workbench */
.wb-grid{display:grid;grid-template-columns:360px minmax(0,1fr);gap:18px;align-items:start}
@media(max-width:1060px){.wb-grid{grid-template-columns:1fr}}
.master-card{padding:16px 16px 14px;margin-bottom:0;position:sticky;top:calc(var(--lw-topbar-height,78px) + 14px);max-height:calc(100vh - 110px);display:flex;flex-direction:column;overflow:hidden}
@media(max-width:1060px){.master-card{position:static;max-height:none}}
.master-tools{display:flex;flex-direction:column;gap:9px;margin-bottom:12px;flex:none}
.master-tools input{width:100%;box-sizing:border-box;padding:8px 10px;font-size:12.5px}
.pill-row{display:flex;gap:6px;flex-wrap:wrap}
.lp button.pill-btn{background:var(--lw-surface-muted);color:var(--lw-muted);border:1px solid var(--lw-border);box-shadow:none;padding:4px 11px;border-radius:999px;font-size:12px;font-weight:550;line-height:1.4;cursor:pointer}
.lp button.pill-btn:hover{border-color:var(--lw-accent);color:var(--lw-text);background:var(--lw-surface)}
.lp button.pill-btn.active{background:var(--lw-accent-soft);color:var(--lw-accent-strong);border-color:var(--lw-accent);font-weight:650}
.exp-list{display:flex;flex-direction:column;gap:9px;overflow-y:auto;padding:2px 4px 2px 1px;min-height:120px}
.lp .exp-item{display:flex;flex-direction:column;gap:7px;border:1px solid var(--lw-border);border-radius:10px;padding:12px 13px;background:var(--lw-surface);color:var(--lw-text);cursor:pointer;transition:border-color .15s,background .15s,box-shadow .15s;text-align:left;width:100%;box-sizing:border-box}
.lp .exp-item:hover{border-color:var(--lw-accent);background:var(--lw-surface-muted)}
.lp .exp-item.selected{border-color:var(--lw-accent);background:var(--lw-surface);box-shadow:inset 3px 0 0 var(--lw-accent),0 2px 10px #196b5816}
.exp-top{display:flex;align-items:flex-start;justify-content:space-between;gap:8px}
.exp-name{font-weight:700;font-size:13.5px;line-height:1.35;word-break:break-word;overflow-wrap:anywhere;flex:1;min-width:0;color:var(--lw-text)}
.exp-top .state{flex:none}
.exp-meta{display:flex;flex-wrap:wrap;gap:4px 7px;font-size:11.5px;color:var(--lw-muted);align-items:center}
.exp-tag{display:inline-block;padding:1px 7px;border-radius:5px;font-size:11px;background:var(--lw-surface-muted);border:1px solid var(--lw-border);color:var(--lw-text);max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.exp-err-preview{padding:5px 8px;border-radius:6px;background:var(--lw-danger-bg);border:1px solid var(--lw-danger-border);color:var(--lw-danger);font-size:11.5px;line-height:1.45;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;word-break:break-word}

/* Progress bar */
.pbar-wrap{display:flex;align-items:center;gap:8px}
.pbar{flex:1;height:7px;border-radius:999px;background:var(--lw-surface-muted);overflow:hidden;display:flex}
.pbar.lg{height:10px}
.pseg-done{background:var(--lw-success)}.pseg-run{background:var(--lw-accent)}.pseg-comp{background:var(--lw-task)}.pseg-fail{background:var(--lw-danger)}.pseg-cancel{background:var(--lw-border)}
.pbar-text{font-size:11.5px;color:var(--lw-muted);font-variant-numeric:tabular-nums;white-space:nowrap}

/* Detail panel */
.detail-card{margin-bottom:0;border-top-color:var(--lw-accent)}
.detail-head{display:flex;align-items:flex-start;justify-content:space-between;gap:14px;flex-wrap:wrap;padding-bottom:14px;border-bottom:1px solid var(--lw-border);margin-bottom:14px}
.detail-title{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 0 5px;font-size:20px;font-weight:750}
.detail-comment{font-size:13px;color:var(--lw-muted);margin:0 0 6px}
.detail-actions{display:flex;gap:7px;flex-wrap:wrap;align-items:center}
.meta-chips{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:14px}
.meta-chip{font-size:12px;padding:3px 9px;border-radius:6px;background:var(--lw-surface-muted);border:1px solid var(--lw-border);color:var(--lw-muted)}
.meta-chip b{color:var(--lw-text);font-weight:600}
.err-banner{border:1px solid var(--lw-danger-border);background:var(--lw-danger-bg);border-radius:10px;padding:12px 14px;margin-bottom:16px}
.err-banner-head{font-size:13px;font-weight:700;color:var(--lw-danger);margin-bottom:8px;display:flex;align-items:center;justify-content:space-between;gap:8px}
.err-group{display:flex;align-items:flex-start;justify-content:space-between;gap:10px;padding:7px 0;border-top:1px solid var(--lw-danger-border)}
.err-group:first-of-type{border-top:0;padding-top:0}
.err-group-msg{font:12px/1.55 ui-monospace,Menlo,monospace;color:var(--lw-danger);word-break:break-word;flex:1}
.err-count-pill{flex:none;font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;background:var(--lw-surface);border:1px solid var(--lw-danger-border);color:var(--lw-danger)}
.cell-tools{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.cell-tools input{min-width:200px;padding:6px 10px;font-size:12.5px}
.cell-table td{font-size:12.5px}
.cell-st-row{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.attempt-pill{display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11.5px;font-weight:600;color:var(--lw-muted);background:var(--lw-surface-muted);border:1px solid var(--lw-border);white-space:nowrap}
.lp select.attempt-sel{width:auto;min-width:98px;max-width:148px;padding:4px 8px;height:auto;font-size:12px;line-height:1.4;border-radius:7px;border:1px solid var(--lw-border);background:var(--lw-surface-muted);color:var(--lw-text);cursor:pointer}
.lp select.attempt-sel.hist{border-color:var(--lw-warning-border);background:var(--lw-warning-bg);color:var(--lw-warning)}
.attempt-col{white-space:nowrap}
.attempt-hist-note{font-size:11px;color:var(--lw-warning);margin-top:3px}
.cell-err{margin-top:5px;font:11.5px/1.5 ui-monospace,Menlo,monospace;color:var(--lw-danger);background:var(--lw-danger-bg);border:1px solid var(--lw-danger-border);border-radius:6px;padding:4px 8px;word-break:break-word;max-width:440px}
.cell-acts{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.reward-pill{display:inline-block;padding:2px 8px;border-radius:6px;font-variant-numeric:tabular-nums;font-weight:700;font-size:12px;background:var(--lw-surface-muted);border:1px solid var(--lw-border)}
.reward-pill.hi{background:var(--lw-success-bg);border-color:var(--lw-success-border);color:var(--lw-success)}
.reward-pill.mid{background:var(--lw-warning-bg);border-color:var(--lw-warning-border);color:var(--lw-warning)}

/* Live Log Panel */
.log-panel{margin-top:18px;border:1px solid var(--lw-border);border-radius:11px;background:var(--lw-code-bg);overflow:hidden}
.log-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:9px 13px;border-bottom:1px solid var(--lw-border);background:var(--lw-surface-muted);font-size:12.5px}
.log-head-left{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.log-head-right{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.log-body{margin:0!important;border:0!important;border-radius:0!important;max-height:420px;padding:12px 14px!important;font-size:11.5px!important}

/* Trials Table */
.filters{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
.filters select,.filters input{min-width:170px}
.reward{font-variant-numeric:tabular-nums;font-weight:700}
.lp td .sub{display:block;color:var(--lw-muted);font-size:11.5px;margin-top:2px}
tr.trial{cursor:pointer}tr.trial:hover td{background:var(--lw-surface-muted)}
"""

RUNS_I18N_KEYS = (
    "runs_loading",
    "runs_count_suffix",
    "runs_attempts_suffix",
    "runs_all_experiments",
    "runs_all_statuses",
    "runs_empty",
    "runs_btn_new",
    "runs_btn_close_new",
    "runs_kpi_models_warn",
    "runs_kpi_models_missing_key",
    "runs_exp_empty",
    "runs_exp_select_hint",
    "runs_exp_retry",
    "runs_exp_retry_cell",
    "runs_exp_retry_cell_confirm",
    "runs_exp_rejudge",
    "runs_concurrency_btn",
    "runs_concurrency_global",
    "runs_concurrency_unlimited",
    "runs_concurrency_save",
    "runs_concurrency_saved",
    "runs_exp_concurrency_edit",
    "runs_exp_rejudge_cell",
    "runs_exp_rejudge_cell_confirm",
    "runs_exp_rejudge_confirm",
    "runs_exp_stop_cell",
    "runs_exp_stop_cell_confirm",
    "runs_exp_clone",
    "runs_exp_cancel",
    "runs_exp_delete",
    "runs_exp_delete_confirm",
    "runs_exp_retry_confirm",
    "runs_exp_cloned_msg",
    "runs_exp_error_banner_title",
    "runs_exp_error_affected",
    "runs_exp_view_sample_log",
    "runs_cell_search",
    "runs_cell_filter_all",
    "runs_cell_filter_active",
    "runs_cell_filter_failed",
    "runs_cell_filter_done",
    "runs_cell_trajectory",
    "runs_cell_log",
    "runs_cell_elapsed_running",
    "runs_attempt_label",
    "runs_attempt_latest_tag",
    "runs_attempt_viewing_history",
    "runs_timeout_agent",
    "runs_timeout_world",
    "runs_col_task",
    "runs_col_harness",
    "runs_col_model",
    "runs_col_attempt",
    "runs_col_status",
    "runs_col_reward",
    "runs_col_duration",
    "runs_col_actions",
    "runs_log_title",
    "runs_log_tab_cell",
    "runs_log_tab_gateway",
    "runs_log_autofollow",
    "runs_log_copy",
    "runs_log_copied",
    "runs_log_close",
    "runs_log_refresh",
    "runs_model_warn_none",
    "runs_model_warn_unset",
    "runs_model_go_config",
    "runs_task_search",
    "runs_task_select_all",
    "runs_task_clear_all",
    "submit_no_models",
    "submit_no_roots",
    "submit_no_tasks",
    "submit_collection_count_prefix",
    "submit_collection_count_suffix",
    "submit_fact_dir",
    "submit_fact_tasks",
    "submit_fact_collection_prefix",
    "submit_fact_selected_suffix",
    "submit_fact_concurrency",
    "submit_fact_rounds",
    "submit_fact_board",
    "submit_board_yes",
    "submit_board_no",
    "submit_rounds_suffix",
    "submit_formula_tasks",
    "submit_formula_harnesses",
    "submit_formula_models",
    "submit_confirm",
    "submit_submitting",
    "submit_log_empty",
    "submit_cancel_confirm",
    "submit_actor_model",
    "submit_judge_model",
)

RUNS_SCRIPT = r"""
let OPT = {models: [], model_details: [], harnesses: [], defaults: {}};
let ROOTS = [], TASKS = [];
let EXPERIMENTS = [], RUNS = [];
let SELECTED_EXP = null, DETAIL = null;
const SELECTED_ATTEMPTS = {}; // `${exp}:${cellIndex}` -> attempt number (null/unset = latest)
let EXP_FILTER = 'all', CELL_FILTER = 'all', ACTIVE_TAB = 'experiments';
let LOG_STATE = null; // {exp, index, task, harness, source, autofollow}
let POLL_TIMER = null, LOG_TIMER = null;
let SUBMIT_OPEN = false;

function fmtDur(start, end) {
  if (!start) return '—';
  const s0 = typeof start === 'number' ? start : Date.parse(start) / 1000;
  if (!Number.isFinite(s0)) return '—';
  const s1 = end ? (typeof end === 'number' ? end : Date.parse(end) / 1000) : Date.now() / 1000;
  const sec = Math.max(0, Math.round(s1 - s0));
  if (sec < 60) return sec + 's';
  const m = Math.floor(sec / 60), r = sec % 60;
  if (m < 60) return `${m}m ${r}s`;
  const h = Math.floor(m / 60), rm = m % 60;
  return `${h}h ${rm}m`;
}
function rewardText(r) { return r == null ? '—' : Number(r).toFixed(2); }
function rewardBadge(r) {
  if (r == null) return '<span class="hint">—</span>';
  const v = Number(r);
  const cls = v >= 0.7 ? 'hi' : (v >= 0.3 ? 'mid' : '');
  return `<span class="reward-pill ${cls}">${v.toFixed(2)}</span>`;
}
function isCellFaulted(c) {
  return c.state === 'failed' || String(c.status || '').endsWith('_FAULTED');
}
function isCellActive(c) {
  return c.state === 'running' || c.state === 'compiling' || c.state === 'queued';
}
function expHasFailure(g) {
  return (g.failed || 0) > 0 || (g.faulted || 0) > 0 || (g.counts && (g.counts.failed || 0) > 0);
}
function progressBarHtml(counts, total, faulted, large) {
  const n = Math.max(1, total || 0);
  const doneOk = Math.max(0, (counts.done || 0) - (faulted || 0));
  const failN = (counts.failed || 0) + (faulted || 0);
  const runN = counts.running || 0;
  const compN = counts.compiling || 0;
  const cancN = counts.cancelled || 0;
  const seg = (cls, k) => k > 0 ? `<span class="${cls}" style="width:${(100 * k / n).toFixed(1)}%"></span>` : '';
  const finished = (counts.done || 0) + (counts.failed || 0) + cancN;
  return `<div class="pbar-wrap"><div class="pbar${large ? ' lg' : ''}">${seg('pseg-done', doneOk)}${seg('pseg-run', runN)}${seg('pseg-comp', compN)}${seg('pseg-fail', failN)}${seg('pseg-cancel', cancN)}</div><span class="pbar-text">${finished}/${total}</span></div>`;
}

// ---------- Submit drawer ----------
function setSubmitOpen(open) {
  SUBMIT_OPEN = !!open;
  $('submitPanel').classList.toggle('open', SUBMIT_OPEN);
  $('btnToggleNew').textContent = SUBMIT_OPEN ? T.runs_btn_close_new : T.runs_btn_new;
}
function modelMap() {
  return Object.fromEntries((OPT.model_details || []).map(m => [m.name, m]));
}
function chips(host, name, rows, checkedVals) {
  const mmap = modelMap();
  host.innerHTML = rows.map(r => {
    const info = name === 'model' ? mmap[r.id] : null;
    const dot = info ? `<span class="key-dot ${info.key_set ? 'ok' : 'bad'}" title="${esc(info.credential)}"></span>` : '';
    return `<label class="chip-opt"><input type="checkbox" name="${name}" value="${esc(r.id)}" ${checkedVals.includes(r.id) ? 'checked' : ''}>${dot}${esc(r.label || r.id)}</label>`;
  }).join('') || `<span class="hint">${esc(T.submit_no_models)}</span>`;
  host.querySelectorAll('input').forEach(i => i.addEventListener('change', summarize));
}
function checked(n) { return [...document.querySelectorAll(`input[name=${n}]:checked`)].map(i => i.value); }
function formData() {
  const f = $('form'), scope = f.scope.value;
  return {
    name: f.name.value.trim(),
    comment: f.comment.value.trim(),
    package_root: f.package_root.value,
    collection: scope === 'collection' ? f.collection.value : '',
    task_ids: scope === 'tasks' ? checked('task') : [],
    models: checked('model'),
    harnesses: checked('harness'),
    actor_model: f.actor_model.value,
    judge_model: f.judge_model.value,
    concurrency: f.concurrency.value,
    agent_timeout_sec: Math.round(Number(f.agent_hours.value) * 3600) || '',
    record_video: f.record_video.checked,
    publish_board: f.publish_board.checked,
  };
}
function updateModelWarning(v) {
  const box = $('modelWarn');
  const details = OPT.model_details || [];
  if (!details.length) {
    box.style.display = 'flex';
    box.className = 'callout';
    box.innerHTML = `<span>${esc(T.runs_model_warn_none)}</span><a href="${esc(lwUrl('/models'))}">${esc(T.runs_model_go_config)}</a>`;
    return;
  }
  const mmap = modelMap();
  const picked = [...new Set([...(v.models || []), v.actor_model, v.judge_model].filter(Boolean))];
  const unset = picked.filter(m => mmap[m] && !mmap[m].key_set);
  if (unset.length) {
    box.style.display = 'flex';
    box.className = 'callout danger';
    box.innerHTML = `<span>${esc(T.runs_model_warn_unset)}<b>${esc(unset.join(', '))}</b></span><a href="${esc(lwUrl('/models'))}">${esc(T.runs_model_go_config)}</a>`;
    return;
  }
  box.style.display = 'none';
}
function summarize() {
  const v = formData();
  const tasks = v.collection ? TASKS.length : v.task_ids.length;
  const n = tasks * v.models.length * v.harnesses.length;
  $('big').textContent = n.toLocaleString() + T.runs_count_suffix;
  $('formula').textContent = `${tasks}${T.submit_formula_tasks} × ${v.harnesses.length}${T.submit_formula_harnesses} × ${v.models.length}${T.submit_formula_models}`;
  const root = ROOTS.find(r => r.path === v.package_root);
  $('facts').innerHTML = [
    [T.submit_fact_dir, root ? root.label : '—'],
    [T.submit_fact_tasks, v.collection ? T.submit_fact_collection_prefix + v.collection : v.task_ids.length + T.submit_fact_selected_suffix],
    [T.submit_fact_concurrency, v.concurrency],
    [T.submit_fact_rounds, n && Number(v.concurrency) ? `${Math.ceil(n / Number(v.concurrency))}${T.submit_rounds_suffix}` : '—'],
    [T.submit_fact_board, v.publish_board ? T.submit_board_yes : T.submit_board_no],
  ].map(([k, x]) => `<dt>${esc(k)}</dt><dd>${esc(x)}</dd>`).join('');
  updateModelWarning(v);
}
function renderTaskList(preserveChecked) {
  const f = $('form'), scope = f.scope.value;
  const prev = new Set(preserveChecked || checked('task'));
  if (scope === 'tasks') {
    $('taskTools').style.display = 'flex';
    const q = ($('taskSearch').value || '').trim().toLowerCase();
    const visible = TASKS.filter(t => !q || t.toLowerCase().includes(q));
    $('tasks').innerHTML = visible.length
      ? '<div class="taskgrid">' + visible.map(t => `<label><input type="checkbox" name="task" value="${esc(t)}" ${prev.has(t) ? 'checked' : ''}>${esc(t)}</label>`).join('') + '</div>'
      : `<span class="hint">${esc(T.submit_no_tasks)}</span>`;
    $('tasks').querySelectorAll('input').forEach(i => i.addEventListener('change', summarize));
  } else {
    $('taskTools').style.display = 'none';
    $('tasks').innerHTML = `<div style="margin-bottom:6px">${esc(T.submit_collection_count_prefix)}<b style="color:var(--lw-text)">${TASKS.length}</b>${esc(T.submit_collection_count_suffix)}</div>` + TASKS.map(t => `<span class="pill">${esc(t)}</span>`).join('');
  }
  summarize();
}
async function loadTasks(preserveChecked) {
  const f = $('form'), scope = f.scope.value, coll = scope === 'collection' ? f.collection.value : '';
  if (!f.package_root.value) {
    TASKS = [];
    $('taskTools').style.display = 'none';
    $('tasks').innerHTML = `<span class="hint">${esc(T.submit_no_roots)}</span>`;
    return summarize();
  }
  $('tasks').innerHTML = `<span class="hint">${esc(T.runs_loading)}</span>`;
  try {
    TASKS = (await api(`/api/experiments/tasks?package_root=${encodeURIComponent(f.package_root.value)}&collection=${encodeURIComponent(coll)}`)).tasks;
  } catch (e) {
    TASKS = [];
    $('tasks').innerHTML = `<span class="err">${esc(e.message)}</span>`;
    return summarize();
  }
  renderTaskList(preserveChecked);
}
function rootChanged(preserveChecked) {
  const f = $('form'), root = ROOTS.find(r => r.path === f.package_root.value);
  f.collection.innerHTML = (root?.collections || []).map(c => `<option>${esc(c)}</option>`).join('');
  const has = (root?.collections || []).length > 0;
  f.querySelector('[name=scope][value=collection]').disabled = !has;
  if (!has) f.querySelector('[name=scope][value=tasks]').checked = true;
  scopeChanged(preserveChecked);
}
function scopeChanged(preserveChecked) {
  $('collectionRow').style.display = $('form').scope.value === 'collection' ? '' : 'none';
  loadTasks(preserveChecked);
}
async function submitGroup() {
  if (!confirm(T.submit_confirm)) return;
  $('submit').disabled = true;
  $('msg').textContent = T.submit_submitting;
  try {
    const g = await api('/api/experiments', formData());
    $('msg').textContent = '';
    setSubmitOpen(false);
    switchTab('experiments');
    SELECTED_EXP = g.name;
    DETAIL = g;
    await refreshAll();
  } catch (e) {
    $('msg').innerHTML = `<span class="err">${esc(e.message)}</span>`;
  } finally {
    $('submit').disabled = false;
  }
}
async function cloneConfigFrom(cfg) {
  if (!cfg) return;
  const f = $('form');
  setSubmitOpen(true);
  if (ROOTS.some(r => r.path === cfg.package_root)) {
    f.package_root.value = cfg.package_root;
  }
  const hasColl = Boolean(cfg.collection);
  rootChanged();
  if (hasColl) {
    f.querySelector('[name=scope][value=collection]').checked = true;
    f.collection.value = cfg.collection;
    await loadTasks();
  } else {
    f.querySelector('[name=scope][value=tasks]').checked = true;
    $('collectionRow').style.display = 'none';
    await loadTasks(cfg.tasks || []);
  }
  chips($('models'), 'model', OPT.models.map(m => ({id: m, label: m})), cfg.models || []);
  chips($('harnesses'), 'harness', OPT.harnesses, cfg.harnesses || []);
  if (cfg.actor_model) f.actor_model.value = cfg.actor_model;
  if (cfg.judge_model) f.judge_model.value = cfg.judge_model;
  f.concurrency.value = cfg.concurrency || 1;
  f.agent_hours.value = cfg.agent_timeout_sec ? Math.max(0.2, +(cfg.agent_timeout_sec / 3600).toFixed(1)) : 12;
  f.record_video.checked = !!cfg.record_video;
  f.publish_board.checked = cfg.publish_board !== false;
  const today = new Date().toISOString().slice(0, 10).replace(/-/g, '');
  f.name.value = `${today}-${cfg.name.replace(/^\d{8}-/, '')}`.slice(0, 110);
  f.comment.value = cfg.comment || '';
  $('msg').textContent = T.runs_exp_cloned_msg.replace('{name}', cfg.name);
  summarize();
  $('submitPanel').scrollIntoView({behavior: 'smooth', block: 'start'});
}

// ---------- KPI Strip ----------
function renderKpis() {
  let activeCells = 0, runningExps = 0, failedExps = 0;
  for (const g of EXPERIMENTS) {
    activeCells += (g.counts?.running || 0) + (g.counts?.compiling || 0);
    if (g.state === 'running' || g.state === 'queued') runningExps++;
    if (expHasFailure(g)) failedExps++;
  }
  const scoredRuns = RUNS.filter(r => r.status === 'SCORED');
  const rewards = scoredRuns.map(r => r.reward).filter(v => v != null);
  const avgR = rewards.length ? (rewards.reduce((a, b) => a + b, 0) / rewards.length).toFixed(3) : null;
  const modelDetails = OPT.model_details || [];
  const unsetCount = modelDetails.filter(m => !m.key_set).length;

  $('kpiActiveVal').textContent = String(activeCells);
  $('kpiActiveDot').style.display = activeCells > 0 ? 'inline-block' : 'none';
  $('kpiActiveSub').textContent = runningExps ? `${runningExps} ${STATUS.running}` : '—';

  $('kpiExpVal').textContent = String(EXPERIMENTS.length);
  $('kpiExpSub').textContent = failedExps ? `${failedExps} ${STATUS.failed}` : (EXPERIMENTS.length ? `${EXPERIMENTS.length} ${STATUS.done}` : '—');

  $('kpiTrialsVal').textContent = `${RUNS.length} / ${scoredRuns.length}`;
  $('kpiTrialsSub').textContent = avgR != null ? `Avg Reward ${avgR}` : '—';

  const mkpi = $('kpiModels');
  $('kpiModelsVal').textContent = String(modelDetails.length);
  if (!modelDetails.length) {
    mkpi.classList.add('warn');
    $('kpiModelsSub').textContent = T.runs_kpi_models_warn;
  } else if (unsetCount > 0) {
    mkpi.classList.add('warn');
    $('kpiModelsSub').textContent = `${unsetCount}${T.runs_kpi_models_missing_key}`;
  } else {
    mkpi.classList.remove('warn');
    $('kpiModelsSub').textContent = modelDetails.slice(0, 2).map(m => m.name).join(', ') + (modelDetails.length > 2 ? '…' : '');
  }
  $('tabExpCount').textContent = String(EXPERIMENTS.length);
  $('tabTrialsCount').textContent = String(RUNS.length);
}

// ---------- Master list ----------
function renderExperimentList() {
  const q = ($('expSearch').value || '').trim().toLowerCase();
  const rows = EXPERIMENTS.filter(g => {
    if (EXP_FILTER === 'running' && g.state === 'done') return false;
    if (EXP_FILTER === 'failed' && !expHasFailure(g)) return false;
    if (EXP_FILTER === 'done' && (g.state !== 'done' || expHasFailure(g))) return false;
    if (q) {
      const hay = [g.name, g.comment, ...(g.models || []), ...(g.harnesses || []), g.last_error || ''].join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  const host = $('expList');
  if (!rows.length) {
    host.innerHTML = `<div class="empty">${esc(T.runs_exp_empty)}</div>`;
    return;
  }
  host.innerHTML = rows.map(g => {
    const sel = g.name === SELECTED_EXP ? ' selected' : '';
    const hasFail = expHasFailure(g);
    const badgeCls = g.state === 'running' ? 'running' : (g.state === 'queued' ? 'queued' : (hasFail ? 'failed' : 'done'));
    const badgeTxt = g.state !== 'done' ? (STATUS[g.state] || g.state) : (hasFail ? `${STATUS.failed} ${(g.failed || 0) + (g.faulted || 0)}` : (STATUS.done || 'Done'));
    const tags = [...(g.models || []).slice(0, 2), ...(g.harnesses || []).slice(0, 2)].map(x => `<span class="exp-tag">${esc(x)}</span>`).join('');
    const errLine = g.last_error ? `<div class="exp-err-preview" title="${esc(g.last_error)}">${esc(g.last_error)}</div>` : '';
    return `<div role="button" tabindex="0" class="exp-item${sel}" data-exp="${esc(g.name)}">
      <div class="exp-top"><span class="exp-name">${esc(g.name)}</span><span class="state ${badgeCls}">${esc(badgeTxt)}</span></div>
      ${progressBarHtml(g.counts || {}, g.trials || 0, g.faulted || 0, false)}
      <div class="exp-meta">${tags}<span>${fmtTime(g.submitted_at)}</span></div>
      ${errLine}
    </div>`;
  }).join('');
  host.querySelectorAll('[data-exp]').forEach(el => {
    el.addEventListener('click', () => selectExperiment(el.dataset.exp));
    el.addEventListener('keydown', ev => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); selectExperiment(el.dataset.exp); } });
  });
}

// ---------- Detail inspector ----------
async function selectExperiment(name) {
  SELECTED_EXP = name;
  if (LOG_STATE && LOG_STATE.exp !== name) closeLog();
  renderExperimentList();
  await loadDetail(name);
}
async function loadDetail(name) {
  if (!name) {
    DETAIL = null;
    renderDetail();
    return;
  }
  try {
    DETAIL = await api('/api/experiments/' + encodeURIComponent(name));
  } catch (e) {
    DETAIL = null;
    $('expDetail').innerHTML = `<div class="empty err">${esc(e.message)}</div>`;
    return;
  }
  renderDetail();
}
function renderDetail() {
  const host = $('expDetail');
  if (!DETAIL) {
    host.innerHTML = `<div class="empty">${esc(T.runs_exp_select_hint)}</div>`;
    return;
  }
  const g = DETAIL, cfg = g.config || {}, s = g.summary || {}, c = g.counts || {};
  const retryableCount = (g.cells || []).filter(x => x.state === 'failed' || x.state === 'cancelled' || String(x.status || '').endsWith('_FAULTED')).length;
  const rejudgeableCount = (g.cells || []).filter(x => x.can_rejudge && (x.status !== 'SCORED' || x.reward == null)).length;
  const activeCount = (c.running || 0) + (c.compiling || 0) + (c.queued || 0);
  const badgeCls = g.state !== 'done' ? g.state : ((s.failed || 0) + (s.faulted || 0) > 0 ? 'failed' : 'done');
  const countChips = Object.entries(c).map(([k, v]) => `${CELL[k] || k} ${v}`).join(' · ')
    + (s.avg_reward != null ? ` · Avg Reward ${Number(s.avg_reward).toFixed(3)}` : '');

  const errGroups = g.error_groups || [];
  const errHtml = errGroups.length ? `<div class="err-banner">
    <div class="err-banner-head"><span>${esc(T.runs_exp_error_banner_title)}</span></div>
    ${errGroups.map(eg => `<div class="err-group">
      <span class="err-count-pill">${eg.count} ${esc(T.runs_exp_error_affected)}</span>
      <div class="err-group-msg">${esc(eg.message)}</div>
      <button type="button" class="secondary sm" data-open-log="${eg.indices[0]}">${esc(T.runs_exp_view_sample_log)}</button>
    </div>`).join('')}
  </div>` : '';

  const cq = ($('cellSearch')?.value || '').trim().toLowerCase();
  const filteredCells = (g.cells || []).filter(x => {
    if (CELL_FILTER === 'active' && !isCellActive(x)) return false;
    if (CELL_FILTER === 'failed' && !isCellFaulted(x) && x.status !== 'AGENT_FAILED') return false;
    if (CELL_FILTER === 'done' && (x.state !== 'done' || isCellFaulted(x))) return false;
    if (cq && ![x.task, x.harness, x.model, x.status || x.state, x.error || ''].join(' ').toLowerCase().includes(cq)) return false;
    return true;
  });

  const cellRowsHtml = filteredCells.length ? filteredCells.map(x => {
    const attempts = Array.isArray(x.attempts) ? x.attempts : [];
    const latestAtt = attempts.length ? attempts[attempts.length - 1] : null;
    const cellKey = `${g.name}:${x.index}`;
    const pinnedNo = SELECTED_ATTEMPTS[cellKey];
    const view = (pinnedNo != null ? attempts.find(a => a.attempt === pinnedNo) : null) || latestAtt;
    const isHist = !!(view && latestAtt && view.attempt !== latestAtt.attempt);

    const viewState = view ? view.state : x.state;
    const viewStatus = view ? view.status : x.status;
    const viewErr = view ? view.error : x.error;
    const viewReward = view ? view.reward : x.reward;
    const viewTimeout = view ? view.timeout_reason : x.timeout_reason;
    const viewStart = view && view.started_at != null ? view.started_at : x.started_at;
    const viewEnd = view ? view.finished_at : x.finished_at;

    const stKey = viewStatus || viewState;
    const stLabel = viewStatus ? (STATUS[viewStatus] || viewStatus) : (CELL[viewState] || viewState);
    const timeoutPill = viewTimeout === 'world_deadline'
      ? `<span class="attempt-pill">${esc(T.runs_timeout_world)}</span>`
      : (viewTimeout === 'agent_timeout' ? `<span class="attempt-pill">${esc(T.runs_timeout_agent)}</span>` : '');
    const fmtAtt = n => T.runs_attempt_label.replace('{n}', String(n));

    let attemptCtl = '<span class="hint">—</span>';
    if (attempts.length > 1) {
      const opts = [...attempts].reverse().map(a => {
        const latestSuffix = latestAtt && a.attempt === latestAtt.attempt ? ` (${T.runs_attempt_latest_tag})` : '';
        const text = `${fmtAtt(a.attempt)}${latestSuffix}`;
        const selAttr = view && a.attempt === view.attempt ? ' selected' : '';
        return `<option value="${a.attempt}"${selAttr}>${esc(text)}</option>`;
      }).join('');
      attemptCtl = `<select class="attempt-sel${isHist ? ' hist' : ''}" data-attempt-cell="${x.index}">${opts}</select>`;
    } else if (x.attempt_count >= 1 || attempts.length === 1) {
      const num = view ? view.attempt : (x.attempt_current || 1);
      attemptCtl = `<span class="attempt-pill">${esc(fmtAtt(num))}</span>`;
    }
    const histNote = isHist && latestAtt ? `<div class="attempt-hist-note">${esc(T.runs_attempt_viewing_history.replace('{n}', String(latestAtt.attempt)))}</div>` : '';

    const active = isCellActive(x);
    const viewCanRejudge = !active && Boolean(view ? view.can_rejudge : x.can_rejudge);
    const viewAttemptNum = view ? view.attempt : '';
    const canViewTraj = x.trial_id && (!view || view.viewable !== false);
    const trajHref = attempts.length > 1 && view
      ? lwUrl(`/runs/${x.trial_id}?attempt=${view.attempt}`)
      : lwUrl('/runs/' + x.trial_id);
    const trajBtn = canViewTraj ? `<a class="button secondary sm" href="${esc(trajHref)}" target="_blank">${esc(T.runs_cell_trajectory)}</a>` : '';
    const logBtn = `<button type="button" class="secondary sm" data-cell-log="${x.index}">${esc(T.runs_cell_log)}</button>`;
    const stopBtn = active ? `<button type="button" class="danger sm" data-cell-stop="${x.index}">${esc(T.runs_exp_stop_cell)}</button>` : '';
    const retryBtn = !active ? `<button type="button" class="secondary sm" data-cell-retry="${x.index}">${esc(T.runs_exp_retry_cell)}</button>` : '';
    const rejudgeBtn = viewCanRejudge ? `<button type="button" class="secondary sm" data-cell-rejudge="${x.index}" data-cell-attempt="${esc(viewAttemptNum)}">${esc(T.runs_exp_rejudge_cell)}</button>` : '';
    return `<tr>
      <td><b>${esc(x.task)}</b><span class="sub">#${x.index}</span></td>
      <td>${esc(x.harness)}<span class="sub">${esc(x.model)}</span></td>
      <td class="attempt-col">${attemptCtl}</td>
      <td><div class="cell-st-row"><span class="state ${esc(stKey)}">${esc(stLabel)}</span>${timeoutPill}</div>${histNote}${viewErr ? `<div class="cell-err">${esc(viewErr)}</div>` : ''}</td>
      <td>${rewardBadge(viewReward)}</td>
      <td class="hint">${viewStart ? esc(fmtDur(viewStart, viewEnd)) : '—'}</td>
      <td><div class="cell-acts">${trajBtn}${logBtn}${retryBtn}${rejudgeBtn}${stopBtn}</div></td>
    </tr>`;
  }).join('') : `<tr><td colspan="7" class="empty">—</td></tr>`;

  host.innerHTML = `
    <div class="detail-head">
      <div>
        <div class="detail-title"><span>${esc(g.name)}</span><span class="state ${esc(badgeCls)}">${esc(STATUS[g.state] || g.state)}</span></div>
        ${cfg.comment ? `<p class="detail-comment">${esc(cfg.comment)}</p>` : ''}
        <div class="hint">${fmtTime(cfg.submitted_at)} · ${esc(countChips)}</div>
      </div>
      <div class="detail-actions">
        ${rejudgeableCount > 0 ? `<button type="button" class="sm" id="btnRejudgeExp">${esc(T.runs_exp_rejudge)} (${rejudgeableCount})</button>` : ''}
        ${retryableCount > 0 ? `<button type="button" class="${rejudgeableCount > 0 ? 'secondary ' : ''}sm" id="btnRetryExp">${esc(T.runs_exp_retry)} (${retryableCount})</button>` : ''}
        <button type="button" class="secondary sm" id="btnCloneExp">${esc(T.runs_exp_clone)}</button>
        ${activeCount > 0 ? `<button type="button" class="secondary sm" id="btnCancelExp">${esc(T.runs_exp_cancel)}</button>` : ''}
        <button type="button" class="danger sm" id="btnDeleteExp">${esc(T.runs_exp_delete)}</button>
      </div>
    </div>
    <div class="meta-chips">
      <span class="meta-chip"><b>${esc(T.runs_col_model)}:</b> ${esc((cfg.models || []).join(', '))}</span>
      <span class="meta-chip"><b>${esc(T.runs_col_harness)}:</b> ${esc((cfg.harnesses || []).join(', '))}</span>
      <span class="meta-chip"><b>${esc(T.submit_actor_model)}:</b> ${esc(cfg.actor_model || '—')}</span>
      <span class="meta-chip"><b>${esc(T.submit_judge_model)}:</b> ${esc(cfg.judge_model || '—')}</span>
      <span class="meta-chip"><b>${esc(T.submit_fact_concurrency)}:</b>
        <input type="number" id="expConcurrencyInput" min="1" max="64" value="${esc(cfg.concurrency || 1)}" style="width:54px;padding:1px 4px;margin:0 4px">
        <button type="button" class="secondary sm" id="btnSaveExpConcurrency" style="padding:1px 6px">${esc(T.runs_concurrency_save)}</button>
      </span>
    </div>
    <div style="margin-bottom:14px">${progressBarHtml(c, s.total || (g.cells || []).length, s.faulted || 0, true)}</div>
    ${errHtml}
    <div class="cell-tools">
      <div class="pill-row" id="cellFilterRow">
        <button type="button" class="pill-btn${CELL_FILTER === 'all' ? ' active' : ''}" data-cf="all">${esc(T.runs_cell_filter_all)} (${(g.cells || []).length})</button>
        <button type="button" class="pill-btn${CELL_FILTER === 'active' ? ' active' : ''}" data-cf="active">${esc(T.runs_cell_filter_active)} (${activeCount})</button>
        <button type="button" class="pill-btn${CELL_FILTER === 'failed' ? ' active' : ''}" data-cf="failed">${esc(T.runs_cell_filter_failed)} (${(s.failed || 0) + (s.faulted || 0)})</button>
        <button type="button" class="pill-btn${CELL_FILTER === 'done' ? ' active' : ''}" data-cf="done">${esc(T.runs_cell_filter_done)} (${Math.max(0, (c.done || 0) - (s.faulted || 0))})</button>
      </div>
      <input type="text" id="cellSearch" value="${esc(cq)}" placeholder="${esc(T.runs_cell_search)}">
    </div>
    <div style="overflow:auto">
      <table class="cell-table">
        <thead><tr>
          <th>${esc(T.runs_col_task)}</th>
          <th>${esc(T.runs_col_harness)} / ${esc(T.runs_col_model)}</th>
          <th>${esc(T.runs_col_attempt)}</th>
          <th>${esc(T.runs_col_status)}</th>
          <th>${esc(T.runs_col_reward)}</th>
          <th>${esc(T.runs_col_duration)}</th>
          <th>${esc(T.runs_col_actions)}</th>
        </tr></thead>
        <tbody>${cellRowsHtml}</tbody>
      </table>
    </div>
    <div id="logHost"></div>
  `;

  const btnSaveExpConc = $('btnSaveExpConcurrency');
  if (btnSaveExpConc) btnSaveExpConc.addEventListener('click', async () => {
    const val = Number($('expConcurrencyInput').value);
    if (!Number.isInteger(val) || val < 1 || val > 64) return;
    btnSaveExpConc.disabled = true;
    try {
      DETAIL = await api(`/api/experiments/${encodeURIComponent(g.name)}/concurrency`, {concurrency: val}, 'PATCH');
      renderDetail();
      await refreshAll();
    } catch (e) {
      alert(e.message);
    } finally {
      btnSaveExpConc.disabled = false;
    }
  });
  $('cellSearch').addEventListener('input', renderDetail);
  host.querySelectorAll('[data-cf]').forEach(b => b.addEventListener('click', () => { CELL_FILTER = b.dataset.cf; renderDetail(); }));
  host.querySelectorAll('[data-attempt-cell]').forEach(sel => {
    sel.addEventListener('change', () => {
      const idx = Number(sel.dataset.attemptCell);
      const cell = (g.cells || []).find(c => c.index === idx);
      const latest = cell && Array.isArray(cell.attempts) && cell.attempts.length ? cell.attempts[cell.attempts.length - 1].attempt : null;
      const chosen = Number(sel.value);
      const key = `${g.name}:${idx}`;
      if (latest != null && chosen === latest) delete SELECTED_ATTEMPTS[key];
      else SELECTED_ATTEMPTS[key] = chosen;
      renderDetail();
    });
  });
  host.querySelectorAll('[data-open-log],[data-cell-log]').forEach(b => {
    b.addEventListener('click', () => openLog(g.name, Number(b.dataset.openLog ?? b.dataset.cellLog), 'cell'));
  });
  host.querySelectorAll('[data-cell-rejudge]').forEach(b => {
    b.addEventListener('click', async () => {
      const idx = Number(b.dataset.cellRejudge);
      const att = b.dataset.cellAttempt ? Number(b.dataset.cellAttempt) : null;
      if (!confirm(T.runs_exp_rejudge_cell_confirm.replace('{idx}', String(idx)))) return;
      b.disabled = true;
      try {
        const body = att ? {indices: [idx], attempt: att} : {indices: [idx]};
        DETAIL = await api(`/api/experiments/${encodeURIComponent(g.name)}/rejudge`, body);
        await refreshAll();
      } catch (e) { alert(e.message); b.disabled = false; }
    });
  });
  if ($('btnRejudgeExp')) {
    $('btnRejudgeExp').addEventListener('click', async () => {
      if (!confirm(T.runs_exp_rejudge_confirm.replace('{name}', g.name))) return;
      try {
        DETAIL = await api(`/api/experiments/${encodeURIComponent(g.name)}/rejudge`, {});
        await refreshAll();
      } catch (e) { alert(e.message); }
    });
  }
  host.querySelectorAll('[data-cell-retry]').forEach(b => {
    b.addEventListener('click', async () => {
      const idx = Number(b.dataset.cellRetry);
      if (!confirm(T.runs_exp_retry_cell_confirm.replace('{idx}', String(idx)))) return;
      b.disabled = true;
      try {
        delete SELECTED_ATTEMPTS[`${g.name}:${idx}`];
        DETAIL = await api(`/api/experiments/${encodeURIComponent(g.name)}/retry`, {indices: [idx]});
        await refreshAll();
      } catch (e) { alert(e.message); b.disabled = false; }
    });
  });
  host.querySelectorAll('[data-cell-stop]').forEach(b => {
    b.addEventListener('click', async () => {
      const idx = Number(b.dataset.cellStop);
      if (!confirm(T.runs_exp_stop_cell_confirm.replace('{name}', g.name).replace('{idx}', String(idx)))) return;
      b.disabled = true;
      try {
        DETAIL = await api(`/api/experiments/${encodeURIComponent(g.name)}/cancel`, {indices: [idx]});
        await refreshAll();
      } catch (e) { alert(e.message); b.disabled = false; }
    });
  });
  if ($('btnRetryExp')) {
    $('btnRetryExp').addEventListener('click', async () => {
      if (!confirm(T.runs_exp_retry_confirm.replace('{name}', g.name))) return;
      try {
        DETAIL = await api(`/api/experiments/${encodeURIComponent(g.name)}/retry`, {});
        await refreshAll();
      } catch (e) { alert(e.message); }
    });
  }
  $('btnCloneExp').addEventListener('click', () => cloneConfigFrom(cfg));
  if ($('btnCancelExp')) {
    $('btnCancelExp').addEventListener('click', async () => {
      if (!confirm(T.submit_cancel_confirm)) return;
      try {
        DETAIL = await api(`/api/experiments/${encodeURIComponent(g.name)}/cancel`, {});
        await refreshAll();
      } catch (e) { alert(e.message); }
    });
  }
  $('btnDeleteExp').addEventListener('click', async () => {
    if (!confirm(T.runs_exp_delete_confirm.replace('{name}', g.name))) return;
    try {
      await api(`/api/experiments/${encodeURIComponent(g.name)}?delete_trials=true`, undefined, 'DELETE');
      closeLog();
      SELECTED_EXP = null;
      DETAIL = null;
      await refreshAll();
    } catch (e) { alert(e.message); }
  });

  if (LOG_STATE && LOG_STATE.exp === g.name) {
    renderLogPanel(false);
  }
}

// ---------- Live Log Viewer ----------
function closeLog() {
  clearTimeout(LOG_TIMER);
  LOG_STATE = null;
  const host = $('logHost');
  if (host) host.innerHTML = '';
}
async function openLog(exp, index, source) {
  const cell = (DETAIL?.cells || []).find(c => c.index === index);
  LOG_STATE = {
    exp,
    index,
    task: cell ? cell.task : `#${index}`,
    harness: cell ? cell.harness : '',
    source: source || 'cell',
    autofollow: cell ? isCellActive(cell) : false,
    lines: [],
    hasGateway: Boolean(cell?.has_gateway_log),
  };
  await fetchLog(true);
}
async function fetchLog(scrollIntoView) {
  if (!LOG_STATE) return;
  clearTimeout(LOG_TIMER);
  try {
    const r = await api(`/api/experiments/${encodeURIComponent(LOG_STATE.exp)}/cells/${LOG_STATE.index}/log?source=${encodeURIComponent(LOG_STATE.source)}&tail=400`);
    LOG_STATE.lines = r.lines || [];
    LOG_STATE.hasGateway = Boolean(r.has_gateway_log);
  } catch (e) {
    LOG_STATE.lines = [e.message];
  }
  renderLogPanel(scrollIntoView);
  if (LOG_STATE && LOG_STATE.autofollow) {
    LOG_TIMER = setTimeout(() => fetchLog(false), 3000);
  }
}
function renderLogPanel(scrollIntoView) {
  const host = $('logHost');
  if (!host || !LOG_STATE) return;
  const text = LOG_STATE.lines.join('\n') || T.submit_log_empty;
  host.innerHTML = `<div class="log-panel">
    <div class="log-head">
      <div class="log-head-left">
        <b>${esc(T.runs_log_title)} · #${LOG_STATE.index} ${esc(LOG_STATE.task)} (${esc(LOG_STATE.harness)})</b>
        <div class="pill-row">
          <button type="button" class="pill-btn${LOG_STATE.source === 'cell' ? ' active' : ''}" id="logTabCell">${esc(T.runs_log_tab_cell)}</button>
          <button type="button" class="pill-btn${LOG_STATE.source === 'gateway' ? ' active' : ''}" id="logTabGw" ${LOG_STATE.hasGateway ? '' : 'disabled'}>${esc(T.runs_log_tab_gateway)}</button>
        </div>
      </div>
      <div class="log-head-right">
        <label class="hint" style="display:inline-flex;align-items:center;gap:5px;cursor:pointer"><input type="checkbox" id="logAuto" ${LOG_STATE.autofollow ? 'checked' : ''}>${esc(T.runs_log_autofollow)}</label>
        <button type="button" class="secondary sm" id="logRef">${esc(T.runs_log_refresh)}</button>
        <button type="button" class="secondary sm" id="logCopy">${esc(T.runs_log_copy)}</button>
        <button type="button" class="secondary sm" id="logClose">${esc(T.runs_log_close)}</button>
      </div>
    </div>
    <pre class="log-body" id="logPre">${esc(text)}</pre>
  </div>`;
  const pre = $('logPre');
  pre.scrollTop = pre.scrollHeight;
  if (scrollIntoView) host.scrollIntoView({behavior: 'smooth', block: 'nearest'});
  $('logTabCell').addEventListener('click', () => { LOG_STATE.source = 'cell'; fetchLog(false); });
  $('logTabGw').addEventListener('click', () => { LOG_STATE.source = 'gateway'; fetchLog(false); });
  $('logAuto').addEventListener('change', ev => { LOG_STATE.autofollow = ev.target.checked; if (LOG_STATE.autofollow) fetchLog(false); else clearTimeout(LOG_TIMER); });
  $('logRef').addEventListener('click', () => fetchLog(false));
  $('logCopy').addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(text); $('logCopy').textContent = T.runs_log_copied; setTimeout(() => { if ($('logCopy')) $('logCopy').textContent = T.runs_log_copy; }, 1200); } catch {}
  });
  $('logClose').addEventListener('click', closeLog);
}

// ---------- All Trials tab ----------
function renderTrials() {
  const exp = $('fExp').value, st = $('fStatus').value, q = $('fQ').value.trim().toLowerCase();
  const rows = RUNS.filter(r => {
    if (exp && r.experiment !== exp) return false;
    if (st === 'faulted' && !String(r.status || '').endsWith('_FAULTED') && r.status !== 'failed' && r.status !== 'interrupted') return false;
    else if (st && st !== 'faulted' && r.status !== st) return false;
    if (q && ![r.task_id, r.harness, r.model, r.name, r.experiment, r.error || ''].join(' ').toLowerCase().includes(q)) return false;
    return true;
  });
  $('count').textContent = rows.length + T.runs_count_suffix;
  $('rows').innerHTML = rows.length ? rows.map(r => {
    const tPill = r.timeout_reason === 'world_deadline'
      ? `<span class="attempt-pill">${esc(T.runs_timeout_world)}</span>`
      : (r.timeout_reason === 'agent_timeout' ? `<span class="attempt-pill">${esc(T.runs_timeout_agent)}</span>` : '');
    return `<tr class="trial" data-id="${esc(r.id)}">
    <td><b>${esc(r.task_id)}</b><span class="sub">${esc(r.experiment || r.name)}</span></td>
    <td>${esc(r.harness)}</td>
    <td>${esc(r.model)}</td>
    <td><div class="cell-st-row"><span class="state ${esc(r.status)}">${esc(STATUS[r.status] || r.status)}</span>${tPill}</div>${r.attempts ? `<span class="sub">${r.attempts}${esc(T.runs_attempts_suffix)}</span>` : ''}${r.error ? `<div class="cell-err">${esc(r.error)}</div>` : ''}</td>
    <td class="reward">${rewardBadge(r.reward)}</td>
    <td>${fmtTime(r.started_at)}</td>
  </tr>`;
  }).join('') : `<tr><td colspan="6" class="empty">${esc(T.runs_empty)}</td></tr>`;
  document.querySelectorAll('tr.trial').forEach(tr => tr.addEventListener('click', () => window.open(lwUrl('/runs/' + tr.dataset.id), '_blank')));
}

function switchTab(tab) {
  ACTIVE_TAB = tab;
  $('tabBtnExp').classList.toggle('active', tab === 'experiments');
  $('tabBtnTrials').classList.toggle('active', tab === 'trials');
  $('expView').style.display = tab === 'experiments' ? '' : 'none';
  $('trialsView').style.display = tab === 'trials' ? '' : 'none';
}

// ---------- Data loading & polling ----------
async function refreshAll() {
  clearTimeout(POLL_TIMER);
  try {
    const [expsRes, runsRes] = await Promise.all([api('/api/experiments'), api('/api/runs')]);
    EXPERIMENTS = expsRes.experiments || [];
    RUNS = runsRes.runs || [];
  } catch (e) {
    $('expList').innerHTML = `<div class="empty err">${esc(e.message)}</div>`;
  }

  // Keep experiment dropdown on All Trials view fresh.
  const expNames = [...new Set(RUNS.map(r => r.experiment).filter(Boolean))].sort();
  const keepExp = $('fExp').value;
  $('fExp').innerHTML = `<option value="">${esc(T.runs_all_experiments)}</option>` + expNames.map(x => `<option ${x === keepExp ? 'selected' : ''}>${esc(x)}</option>`).join('');

  if (SELECTED_EXP && !EXPERIMENTS.some(g => g.name === SELECTED_EXP)) {
    SELECTED_EXP = null;
    DETAIL = null;
  }
  if (!SELECTED_EXP && EXPERIMENTS.length) {
    const active = EXPERIMENTS.find(g => g.state !== 'done');
    SELECTED_EXP = active ? active.name : EXPERIMENTS[0].name;
  }

  renderKpis();
  renderExperimentList();
  renderTrials();
  if (SELECTED_EXP) {
    await loadDetail(SELECTED_EXP);
  } else {
    renderDetail();
  }

  const anyActive = EXPERIMENTS.some(g => g.state !== 'done');
  POLL_TIMER = setTimeout(refreshAll, anyActive ? 4000 : 15000);
}

async function loadConcurrencyPanel() {
  const hint = $('concStatusHint');
  try {
    const st = await api('/api/platform/concurrency');
    $('globalConcInput').value = st.max_concurrent_trials == null ? '' : String(st.max_concurrent_trials);
    const models = new Set([...(OPT.models || []), ...Object.keys(st.per_model || {})]);
    EXPERIMENTS.forEach(e => ((e.config && e.config.models) || []).forEach(m => models.add(m)));
    const perModel = st.per_model || {};
    $('perModelConcHost').innerHTML = [...models].sort().map(m => {
      const val = perModel[m] == null ? '' : String(perModel[m]);
      return `<label style="display:flex;align-items:center;gap:4px;font-size:12px"><span>${esc(m)}:</span><input type="number" class="model-conc-input" data-model="${esc(m)}" min="0" max="512" value="${esc(val)}" placeholder="${esc(T.runs_concurrency_unlimited)}" style="width:72px"></label>`;
    }).join('');
    hint.textContent = '';
  } catch (e) {
    hint.textContent = e.message;
  }
}

async function saveConcurrencyPanel() {
  const btn = $('btnSaveGlobalConc');
  const hint = $('concStatusHint');
  const rawGlobal = $('globalConcInput').value.trim();
  const max_concurrent_trials = rawGlobal === '' || Number(rawGlobal) === 0 ? null : Number(rawGlobal);
  const per_model = {};
  document.querySelectorAll('.model-conc-input').forEach(inp => {
    const v = inp.value.trim();
    if (v !== '' && Number(v) > 0) per_model[inp.dataset.model] = Number(v);
  });
  btn.disabled = true;
  try {
    await api('/api/platform/concurrency', {max_concurrent_trials, per_model}, 'PUT');
    hint.textContent = T.runs_concurrency_saved;
    setTimeout(() => { if (hint.textContent === T.runs_concurrency_saved) hint.textContent = ''; }, 2000);
    await refreshAll();
  } catch (e) {
    alert(e.message);
  } finally {
    btn.disabled = false;
  }
}

async function init() {
  const f = $('form');
  try {
    const [o, s] = await Promise.all([api('/api/experiments/options'), api('/api/experiments/sources')]);
    OPT = o;
    ROOTS = s.package_roots || [];
  } catch (e) {
    $('msg').innerHTML = `<span class="err">${esc(e.message)}</span>`;
  }
  chips($('models'), 'model', OPT.models.map(m => ({id: m, label: m})), OPT.models.slice(0, 1));
  chips($('harnesses'), 'harness', OPT.harnesses || [], ['codex']);
  for (const [sel, def] of [[f.actor_model, OPT.defaults?.actor_model], [f.judge_model, OPT.defaults?.judge_model]]) {
    sel.innerHTML = OPT.models.length
      ? OPT.models.map(m => `<option ${m === def ? 'selected' : ''}>${esc(m)}</option>`).join('')
      : `<option value="">—</option>`;
  }
  f.package_root.innerHTML = ROOTS.map(r => `<option value="${esc(r.path)}">${esc(r.label)}</option>`).join('');
  f.name.value = new Date().toISOString().slice(0, 10).replace(/-/g, '') + '-';

  f.package_root.addEventListener('change', () => rootChanged());
  f.collection.addEventListener('change', () => loadTasks());
  f.querySelectorAll('[name=scope]').forEach(r => r.addEventListener('change', () => scopeChanged()));
  f.actor_model.addEventListener('change', summarize);
  f.judge_model.addEventListener('change', summarize);
  f.concurrency.addEventListener('input', summarize);
  f.publish_board.addEventListener('change', summarize);
  $('taskSearch').addEventListener('input', () => renderTaskList());
  $('btnSelectAllTasks').addEventListener('click', () => {
    $('tasks').querySelectorAll('input[name=task]').forEach(i => { i.checked = true; });
    summarize();
  });
  $('btnClearTasks').addEventListener('click', () => {
    $('tasks').querySelectorAll('input[name=task]').forEach(i => { i.checked = false; });
    summarize();
  });
  $('submit').addEventListener('click', submitGroup);
  $('btnToggleNew').addEventListener('click', () => setSubmitOpen(!SUBMIT_OPEN));
  $('btnCloseForm').addEventListener('click', () => setSubmitOpen(false));
  $('btnConcurrency').addEventListener('click', async () => {
    const panel = $('concurrencyPanel');
    const opening = panel.style.display === 'none';
    panel.style.display = opening ? '' : 'none';
    if (opening) await loadConcurrencyPanel();
  });
  $('btnSaveGlobalConc').addEventListener('click', saveConcurrencyPanel);
  $('btnRefreshAll').addEventListener('click', () => refreshAll());
  $('tabBtnExp').addEventListener('click', () => switchTab('experiments'));
  $('tabBtnTrials').addEventListener('click', () => switchTab('trials'));
  $('expSearch').addEventListener('input', renderExperimentList);
  document.querySelectorAll('[data-ef]').forEach(b => b.addEventListener('click', () => {
    EXP_FILTER = b.dataset.ef;
    document.querySelectorAll('[data-ef]').forEach(x => x.classList.toggle('active', x.dataset.ef === EXP_FILTER));
    renderExperimentList();
  }));
  $('fExp').addEventListener('change', renderTrials);
  $('fStatus').addEventListener('change', renderTrials);
  $('fQ').addEventListener('input', renderTrials);

  rootChanged();
  const qs = new URLSearchParams(location.search);
  const expParam = qs.get('experiment');
  if (expParam) SELECTED_EXP = expParam;
  if (qs.get('new') === '1') setSubmitOpen(true);
  await refreshAll();
  if (!EXPERIMENTS.length && !RUNS.length) setSubmitOpen(true);
}
document.addEventListener('DOMContentLoaded', init);
"""


def runs_page(lang: str = "en") -> str:
    body = f"""<main class="lp">
<div class="lp-head">
  <div>
    <div class="lp-eyebrow">{t(lang, "runs_eyebrow")}</div>
    <h1>{t(lang, "runs_title")}</h1>
    <p>{t(lang, "runs_desc")}</p>
  </div>
  <div class="head-actions">
    <button type="button" class="secondary" id="btnConcurrency">{t(lang, "runs_concurrency_btn")}</button>
    <button type="button" class="secondary" id="btnRefreshAll">{t(lang, "runs_log_refresh")}</button>
    <button type="button" id="btnToggleNew">{t(lang, "runs_btn_new")}</button>
  </div>
</div>

<section id="concurrencyPanel" class="lp-card" style="display:none;margin-bottom:16px;padding:14px 16px">
  <div style="display:flex;flex-wrap:wrap;gap:12px;align-items:center">
    <label style="display:flex;align-items:center;gap:6px;font-size:13px">
      <b>{t(lang, "runs_concurrency_global")}:</b>
      <input type="number" id="globalConcInput" min="0" max="512" placeholder="{t(lang, "runs_concurrency_unlimited")}" style="width:84px">
    </label>
    <div id="perModelConcHost" style="display:flex;flex-wrap:wrap;gap:8px;align-items:center"></div>
    <button type="button" class="sm" id="btnSaveGlobalConc">{t(lang, "runs_concurrency_save")}</button>
    <span id="concStatusHint" class="hint"></span>
  </div>
</section>

<section class="kpi-grid">
  <div class="kpi">
    <div class="kpi-label"><span class="pulse-dot" id="kpiActiveDot" style="display:none"></span>{t(lang, "runs_kpi_active")}</div>
    <div class="kpi-val" id="kpiActiveVal">—</div>
    <div class="kpi-sub" id="kpiActiveSub">—</div>
  </div>
  <div class="kpi">
    <div class="kpi-label">{t(lang, "runs_kpi_experiments")}</div>
    <div class="kpi-val" id="kpiExpVal">—</div>
    <div class="kpi-sub" id="kpiExpSub">—</div>
  </div>
  <div class="kpi">
    <div class="kpi-label">{t(lang, "runs_kpi_trials")}</div>
    <div class="kpi-val" id="kpiTrialsVal">—</div>
    <div class="kpi-sub" id="kpiTrialsSub">—</div>
  </div>
  <a class="kpi" id="kpiModels" href="models">
    <div class="kpi-label">{t(lang, "runs_kpi_models")}</div>
    <div class="kpi-val" id="kpiModelsVal">—</div>
    <div class="kpi-sub" id="kpiModelsSub">—</div>
  </a>
</section>

<section id="submitPanel">
  <div id="modelWarn" class="callout" style="display:none"></div>
  <div class="xs-layout">
    <form id="form" onsubmit="return false">
      <div class="lp-card sub-card">
        <div class="sub-sec">
          <h3><span class="num">1</span>{t(lang, "submit_step1_title")}</h3>
          <p class="lead">{t(lang, "submit_step1_lead")}</p>
          <div class="grid">
            <label class="field">{t(lang, "submit_content_dir")}<select name="package_root"></select></label>
            <div class="field">{t(lang, "submit_scope")}<div class="seg"><label><input type="radio" name="scope" value="collection" checked>{t(lang, "submit_scope_collection")}</label><label><input type="radio" name="scope" value="tasks">{t(lang, "submit_scope_tasks")}</label></div></div>
            <label id="collectionRow" class="field full">{t(lang, "submit_collection")}<select name="collection"></select></label>
            <div class="full">
              <div class="task-tools" id="taskTools" style="display:none">
                <input type="text" id="taskSearch" placeholder="{escape(t(lang, "runs_task_search"))}">
                <button type="button" class="secondary sm" id="btnSelectAllTasks">{t(lang, "runs_task_select_all")}</button>
                <button type="button" class="secondary sm" id="btnClearTasks">{t(lang, "runs_task_clear_all")}</button>
              </div>
              <div id="tasks"></div>
            </div>
          </div>
        </div>
        <div class="sub-sec">
          <h3><span class="num">2</span>{t(lang, "submit_step2_title")}</h3>
          <p class="lead">{t(lang, "submit_step2_lead")}</p>
          <div class="grid">
            <div class="field full">{t(lang, "submit_models")}<div class="chips" id="models"></div></div>
            <div class="field full">{t(lang, "submit_harnesses")}<div class="chips" id="harnesses"></div></div>
          </div>
        </div>
        <div class="sub-sec">
          <h3><span class="num">3</span>{t(lang, "submit_step3_title")}</h3>
          <p class="lead">{t(lang, "submit_step3_lead")}</p>
          <div class="grid">
            <label class="field">{t(lang, "submit_exp_name")} <small>{t(lang, "submit_exp_name_hint")}</small><input type="text" name="name" required></label>
            <label class="field">{t(lang, "submit_comment")} <small>{t(lang, "submit_optional")}</small><input type="text" name="comment"></label>
            <label class="field">{t(lang, "submit_actor_model")} <small>{t(lang, "submit_actor_model_hint")}</small><select name="actor_model"></select></label>
            <label class="field">{t(lang, "submit_judge_model")} <small>{t(lang, "submit_judge_model_hint")}</small><select name="judge_model"></select></label>
            <label class="field">{t(lang, "submit_concurrency")} <small>{t(lang, "submit_concurrency_hint")}</small><input type="number" name="concurrency" min="1" max="64" value="1"></label>
            <label class="field">{t(lang, "submit_timeout")} <small>{t(lang, "submit_timeout_hint")}</small><input type="number" name="agent_hours" min="0.2" step="0.5" value="12"></label>
            <div class="field full"><div class="chips"><label class="chip-opt"><input type="checkbox" name="record_video">{t(lang, "submit_record_video")}</label><label class="chip-opt"><input type="checkbox" name="publish_board" checked>{t(lang, "submit_publish_board")}</label></div></div>
          </div>
        </div>
      </div>
    </form>
    <aside class="side">
      <section class="lp-card">
        <div class="lp-eyebrow">{t(lang, "submit_side_eyebrow")}</div>
        <div class="big" id="big">—</div>
        <div class="formula" id="formula">—</div>
        <dl class="facts" id="facts"></dl>
        <div class="actions">
          <button type="button" id="submit">{t(lang, "submit_btn")}</button>
          <button type="button" class="secondary" id="btnCloseForm">{t(lang, "runs_btn_close_new")}</button>
        </div>
        <div class="msg" id="msg"></div>
      </section>
    </aside>
  </div>
</section>

<div class="ws-tabs">
  <div class="tab-pills">
    <button type="button" id="tabBtnExp" class="active">{t(lang, "runs_tab_experiments")}<span class="tab-count" id="tabExpCount">0</span></button>
    <button type="button" id="tabBtnTrials">{t(lang, "runs_tab_trials")}<span class="tab-count" id="tabTrialsCount">0</span></button>
  </div>
</div>

<section id="expView">
  <div class="wb-grid">
    <div class="lp-card master-card">
      <div class="master-tools">
        <input type="text" id="expSearch" placeholder="{escape(t(lang, "runs_exp_search"))}">
        <div class="pill-row">
          <button type="button" class="pill-btn active" data-ef="all">{t(lang, "runs_filter_all")}</button>
          <button type="button" class="pill-btn" data-ef="running">{t(lang, "runs_filter_running")}</button>
          <button type="button" class="pill-btn" data-ef="failed">{t(lang, "runs_filter_failed")}</button>
          <button type="button" class="pill-btn" data-ef="done">{t(lang, "runs_filter_done")}</button>
        </div>
      </div>
      <div class="exp-list" id="expList"><div class="empty">{t(lang, "runs_loading")}</div></div>
    </div>
    <div class="lp-card detail-card" id="expDetail">
      <div class="empty">{t(lang, "runs_exp_select_hint")}</div>
    </div>
  </div>
</section>

<section id="trialsView" style="display:none">
  <div class="lp-card">
    <div class="filters">
      <select id="fExp"></select>
      <select id="fStatus">
        <option value="">{t(lang, "runs_all_statuses")}</option>
        <option value="SCORED">{t(lang, "runs_filter_scored")}</option>
        <option value="running">{t(lang, "runs_filter_running")}</option>
        <option value="faulted">{t(lang, "runs_cell_filter_failed")}</option>
        <option value="AGENT_FAILED">Agent Failed</option>
      </select>
      <input type="text" id="fQ" placeholder="{escape(t(lang, "runs_search_placeholder"))}">
      <span class="hint" id="count"></span>
    </div>
    <div style="overflow:auto">
      <table>
        <thead><tr>
          <th>{t(lang, "runs_col_task")}</th>
          <th>{t(lang, "runs_col_harness")}</th>
          <th>{t(lang, "runs_col_model")}</th>
          <th>{t(lang, "runs_col_status")}</th>
          <th>{t(lang, "runs_col_reward")}</th>
          <th>{t(lang, "runs_col_started")}</th>
        </tr></thead>
        <tbody id="rows"><tr><td colspan="6" class="empty">{t(lang, "runs_loading")}</td></tr></tbody>
      </table>
    </div>
  </div>
</section>
</main>"""
    return page(t(lang, "runs_title"), "runs", body, lang=lang, i18n_keys=RUNS_I18N_KEYS, style=RUNS_STYLE, script=RUNS_SCRIPT)


def submit_page(lang: str = "en") -> str:
    """Backwards-compatible alias for the merged Experiments & Runs workspace."""
    return runs_page(lang)


# ---------------------------------------------------------------- evaluate

EVAL_STYLE = r"""
.filters{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.matrix td,.matrix th{text-align:center}.matrix td:first-child,.matrix th:first-child{text-align:left}
.cell{display:flex;flex-direction:column;align-items:center;gap:2px;padding:6px 4px;border-radius:8px}
.cell b{font-size:18px;font-variant-numeric:tabular-nums}
.cell span{font-size:11px;color:var(--lw-muted)}
.summary{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:20px}
@media(max-width:900px){.summary{grid-template-columns:repeat(2,minmax(0,1fr))}}
.stat{background:var(--lw-surface);border:1px solid var(--lw-border);border-radius:12px;padding:16px 18px;box-shadow:var(--lw-shadow)}
.stat b{display:block;font-size:28px;letter-spacing:-.5px;font-variant-numeric:tabular-nums}.stat span{color:var(--lw-muted);font-size:12.5px}
.tr-cell a{display:inline-block;min-width:44px;text-align:center;padding:2px 6px;border-radius:6px;text-decoration:none;font-variant-numeric:tabular-nums;font-weight:600}
"""

EVAL_I18N_KEYS = (
    "runs_all_experiments",
    "eval_stat_trials",
    "eval_stat_finished",
    "eval_stat_avg",
    "eval_stat_scored",
    "eval_col_mh",
    "eval_col_total",
    "eval_col_task",
    "eval_col_avg",
    "eval_finished_suffix",
    "eval_empty",
)

EVAL_SCRIPT = r"""
let ROWS=[];
const FINISHED=r=>!['running','queued','done'].includes(r.status);
function tone(r){if(r==null)return 'var(--lw-surface-muted)';const v=Math.max(0,Math.min(1,r));return `color-mix(in srgb, var(--lw-accent) ${Math.round(v*55)}%, var(--lw-surface))`}
function avg(xs){const v=xs.filter(x=>x!=null);return v.length?v.reduce((a,b)=>a+b,0)/v.length:null}
function render(){
  const exp=$('fExp').value, rows=ROWS.filter(r=>!exp||r.experiment===exp), finished=rows.filter(FINISHED);
  const scored=finished.filter(r=>r.reward!=null);
  const stats=[[rows.length,T.eval_stat_trials],[finished.length,T.eval_stat_finished],[scored.length?avg(scored.map(r=>r.reward)).toFixed(3):'—',T.eval_stat_avg],[finished.length?Math.round(100*scored.length/finished.length)+'%':'—',T.eval_stat_scored]];
  $('summary').innerHTML=stats.map(([v,l])=>`<div class="stat"><b>${esc(v)}</b><span>${esc(l)}</span></div>`).join('');
  const models=[...new Set(rows.map(r=>r.model))].sort(), harnesses=[...new Set(rows.map(r=>r.harness))].sort();
  $('mhead').innerHTML=`<tr><th>${esc(T.eval_col_mh)}</th>`+harnesses.map(h=>`<th>${esc(h)}</th>`).join('')+`<th>${esc(T.eval_col_total)}</th></tr>`;
  const cell=list=>{const a=avg(list.map(r=>r.reward)),done=list.filter(FINISHED).length;return `<div class="cell" style="background:${tone(a)}"><b>${a==null?'—':a.toFixed(3)}</b><span>${done}/${list.length}${esc(T.eval_finished_suffix)}</span></div>`};
  $('mbody').innerHTML=models.length?models.map(m=>'<tr><td><b>'+esc(m)+'</b></td>'+harnesses.map(h=>`<td>${cell(rows.filter(r=>r.model===m&&r.harness===h))}</td>`).join('')+`<td>${cell(rows.filter(r=>r.model===m))}</td></tr>`).join(''):`<tr><td class="empty" colspan="2">${esc(T.eval_empty)}</td></tr>`;
  const tasks=[...new Set(rows.map(r=>r.task_id))].sort();
  const cols=[...new Set(rows.map(r=>r.model+' · '+r.harness))].sort();
  $('thead').innerHTML=`<tr><th>${esc(T.eval_col_task)}</th>`+cols.map(c=>`<th>${esc(c)}</th>`).join('')+`<th>${esc(T.eval_col_avg)}</th></tr>`;
  $('tbody').innerHTML=tasks.map(t=>{const tr=rows.filter(r=>r.task_id===t);return '<tr><td>'+esc(t)+'</td>'+cols.map(c=>{const r=tr.find(x=>x.model+' · '+x.harness===c);if(!r)return '<td class="hint">—</td>';const v=r.reward;return `<td class="tr-cell"><a href="${esc(lwUrl('/runs/'+r.id))}" target="_blank" style="background:${tone(v)};color:var(--lw-text)" title="${esc(STATUS[r.status]||r.status)}">${v==null?esc(STATUS[r.status]||r.status):v.toFixed(2)}</a></td>`}).join('')+`<td><b>${(a=>a==null?'—':a.toFixed(3))(avg(tr.map(r=>r.reward)))}</b></td></tr>`}).join('')||'<tr><td class="empty">—</td></tr>';
}
async function load(){try{ROWS=(await api('/api/runs')).runs}catch(e){$('summary').innerHTML=`<p class="err">${esc(e.message)}</p>`;return}
  const exps=[...new Set(ROWS.map(r=>r.experiment).filter(Boolean))].sort(),keep=$('fExp').value;
  $('fExp').innerHTML=`<option value="">${esc(T.runs_all_experiments)}</option>`+exps.map(x=>`<option ${x===keep?'selected':''}>${esc(x)}</option>`).join('');render()}
$('fExp').addEventListener('change',render);load();setInterval(load,30000);
"""


def evaluate_page(lang: str = "en") -> str:
    body = f"""<main class="lp">
<div class="lp-head"><div><div class="lp-eyebrow">{t(lang, "eval_eyebrow")}</div><h1>{t(lang, "eval_title")}</h1>
<p>{t(lang, "eval_desc")}</p></div>
<div class="filters"><select id="fExp"></select></div></div>
<div class="summary" id="summary"></div>
<section class="lp-card"><h2>{t(lang, "eval_matrix_title")}</h2><div style="overflow:auto"><table class="matrix"><thead id="mhead"></thead><tbody id="mbody"></tbody></table></div></section>
<section class="lp-card"><h2>{t(lang, "eval_tasks_title")}</h2><div style="overflow:auto"><table><thead id="thead"></thead><tbody id="tbody"></tbody></table></div></section>
</main>"""
    return page(t(lang, "eval_title"), "evaluate", body, lang=lang, i18n_keys=EVAL_I18N_KEYS, style=EVAL_STYLE, script=EVAL_SCRIPT)


# ---------------------------------------------------------------- models

MODELS_STYLE = r"""
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px 20px}.full{grid-column:1/-1}
.field{display:flex;flex-direction:column;gap:6px;font-size:13px;font-weight:600}.field small{color:var(--lw-muted);font-weight:400;font-size:12px}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip-opt{display:inline-flex;align-items:center;gap:7px;padding:7px 13px;border:1px solid var(--lw-border);border-radius:999px;background:var(--lw-surface-muted);font-size:13px;font-weight:500;cursor:pointer}
.chip-opt input{accent-color:var(--lw-primary);margin:0}
.chip-opt:has(input:checked){border-color:var(--lw-accent);background:var(--lw-accent-soft);color:var(--lw-accent-strong)}
.tag{display:inline-block;padding:1px 7px;border-radius:5px;font-size:11px;margin:1px 3px 1px 0;background:var(--lw-surface-muted);border:1px solid var(--lw-border)}
.ok{color:var(--lw-success)}.bad{color:var(--lw-danger)}
.lp button.link{background:none;color:var(--lw-accent);padding:0;border:0;box-shadow:none;font-size:12px;font-weight:500}
.lp button.link:hover{background:none;text-decoration:underline}
.lp textarea.compact{height:38px;min-height:38px;line-height:1.4;resize:vertical;box-sizing:border-box}
.banner{display:none;padding:9px 12px;border-radius:8px;background:var(--lw-accent-soft);margin:0 0 12px;font-size:13px}
.editing .banner{display:block}
"""

MODELS_I18N_KEYS = (
    "models_default_base",
    "models_vision_yes",
    "models_key_set",
    "models_key_unset",
    "models_key_none",
    "models_action_test",
    "models_testing",
    "models_test_ok",
    "models_test_draft_ok",
    "models_test_draft_fail",
    "models_action_edit",
    "models_action_delete",
    "models_empty",
    "models_confirm_delete",
    "models_edit_banner_prefix",
    "models_edit_banner_suffix",
    "models_btn_save",
    "models_btn_add",
    "models_form_edit",
    "models_form_add",
    "models_saved",
)

MODELS_SCRIPT = r"""
let MODELS={}, EDITING=null;
const EP={'/v1/messages':'Anthropic','/v1/chat/completions':'OpenAI','/v1/responses':'Responses'};
function credCell(m){
  if(m.credential==='anonymous')return `<span class="ok">${esc(T.models_key_none)}</span>`;
  if(m.credential==='set')return `<span class="ok">${esc(T.models_key_set)}</span>${m.key_env?`<div class="hint">${esc(m.key_env)}</div>`:''}`;
  return `<span class="bad">${esc(T.models_key_unset)}</span>${m.key_env?`<div class="hint">${esc(m.key_env)}</div>`:''}`;
}
function rowHtml(m){return `<tr><td><b>${esc(m.name)}</b></td><td><code>${esc(m.upstream_model)}</code> <span class="tag">${esc(m.provider)}</span><div class="hint">${esc(m.api_base||T.models_default_base)}</div></td><td>${m.supported_endpoints.map(e=>`<span class="tag">${esc(EP[e]||e)}</span>`).join('')}</td><td>${m.max_input_tokens!=null?m.max_input_tokens.toLocaleString():'—'} / ${m.max_output_tokens!=null?m.max_output_tokens.toLocaleString():'—'}</td><td>${esc(m.max_parallel_requests??'—')}</td><td>${m.supports_vision?esc(T.models_vision_yes):'—'}</td><td>${credCell(m)}</td><td><button type="button" class="link" data-test="${esc(m.name)}">${esc(T.models_action_test)}</button> <button type="button" class="link" data-edit="${esc(m.name)}">${esc(T.models_action_edit)}</button> <button type="button" class="link" data-del="${esc(m.name)}">${esc(T.models_action_delete)}</button><div class="hint" data-test-res="${esc(m.name)}"></div></td></tr>`}
async function testModel(name, btn){
  const out=document.querySelector(`[data-test-res="${CSS.escape(name)}"]`);
  btn.disabled=true; if(out){out.className='hint'; out.textContent=T.models_testing;}
  try{
    const r=await api('/api/models/'+encodeURIComponent(name)+'/test', {});
    if(out){
      if(r.ok){out.className='ok'; out.textContent=`${T.models_test_ok} (${r.latency_ms}ms)`;}
      else{out.className='bad'; out.textContent=r.error||'Failed';}
    }
  }catch(e){if(out){out.className='bad'; out.textContent=e.message;}}
  finally{btn.disabled=false;}
}
async function load(){try{const r=await api('/api/models');MODELS=Object.fromEntries(r.models.map(m=>[m.name,m]));$('rows').innerHTML=r.models.length?r.models.map(rowHtml).join(''):`<tr><td colspan="8" class="empty">${esc(T.models_empty)}</td></tr>`;
  $('rows').querySelectorAll('[data-test]').forEach(b=>b.addEventListener('click',()=>testModel(b.dataset.test,b)));
  $('rows').querySelectorAll('[data-edit]').forEach(b=>b.addEventListener('click',()=>edit(b.dataset.edit)));
  $('rows').querySelectorAll('[data-del]').forEach(b=>b.addEventListener('click',async()=>{if(!confirm(T.models_confirm_delete+b.dataset.del+'?'))return;try{await api('/api/models/'+encodeURIComponent(b.dataset.del),undefined,'DELETE');load()}catch(e){alert(e.message)}}))}catch(e){$('rows').innerHTML=`<tr><td colspan="8" class="err">${esc(e.message)}</td></tr>`}}
function edit(name){const m=MODELS[name],f=$('form');EDITING=name;f.classList.add('editing');$('banner').textContent=T.models_edit_banner_prefix+name+T.models_edit_banner_suffix;
  f.name.value=m.name;f.name.readOnly=true;f.upstream_model.value=m.upstream_model;f.api_base.value=m.api_base||'';f.key_env.value=m.key_env||'';f.api_key.value='';f.max_input_tokens.value=m.max_input_tokens||'';f.max_output_tokens.value=m.max_output_tokens||'';f.max_parallel_requests.value=m.max_parallel_requests||'';f.provider_stop_sequences.value=(m.provider_stop_sequences||[]).join('\n');
  f.querySelectorAll('[name=endpoint]').forEach(c=>c.checked=m.supported_endpoints.includes(c.value));f.supports_vision.checked=m.supports_vision;f.send_reasoning_content.checked=m.send_reasoning_content;f.disable_thinking.checked=!!(m.extra_body&&m.extra_body.thinking);
  $('save').textContent=T.models_btn_save;$('stop').style.display='';$('formtitle').textContent=T.models_form_edit;f.scrollIntoView({behavior:'smooth'})}
function stopEdit(){const f=$('form');EDITING=null;f.reset();f.classList.remove('editing');f.name.readOnly=false;$('save').textContent=T.models_btn_add;$('stop').style.display='none';$('formtitle').textContent=T.models_form_add}
function collectForm(){const f=$('form');return{name:f.name.value.trim(),upstream_model:f.upstream_model.value.trim(),api_base:f.api_base.value.trim(),key_env:f.key_env.value.trim(),api_key:f.api_key.value,max_input_tokens:f.max_input_tokens.value,max_output_tokens:f.max_output_tokens.value,max_parallel_requests:f.max_parallel_requests.value,provider_stop_sequences:f.provider_stop_sequences.value,supported_endpoints:[...f.querySelectorAll('[name=endpoint]:checked')].map(c=>c.value),supports_vision:f.supports_vision.checked,send_reasoning_content:f.send_reasoning_content.checked,disable_thinking:f.disable_thinking.checked}}
async function testDraft(){const body={...collectForm(),original:EDITING||''};$('testDraft').disabled=true;$('msg').innerHTML=`<span class="hint">${esc(T.models_testing)}</span>`;try{const r=await api('/api/models/test',body);if(r.ok){$('msg').innerHTML=`<span class="ok">✓ ${esc(T.models_test_draft_ok)} (${esc(r.latency_ms)}ms · ${esc(r.model)})</span>`;}else{$('msg').innerHTML=`<span class="err">✗ ${esc(T.models_test_draft_fail)}${esc(r.error||'Failed')}</span>`;}}catch(e){$('msg').innerHTML=`<span class="err">✗ ${esc(T.models_test_draft_fail)}${esc(e.message)}</span>`;}finally{$('testDraft').disabled=false;}}
async function save(){const body=collectForm();
  $('save').disabled=true;$('msg').textContent='';try{if(EDITING)await api('/api/models/'+encodeURIComponent(EDITING),body,'PUT');else await api('/api/models',body);$('msg').innerHTML=`<span class="ok">${esc(T.models_saved)}</span>`;stopEdit();load()}catch(e){$('msg').innerHTML=`<span class="err">${esc(e.message)}</span>`}finally{$('save').disabled=false}}
$('save').addEventListener('click',save);$('testDraft').addEventListener('click',testDraft);$('stop').addEventListener('click',stopEdit);load();
"""


def models_page(models_path: str, credentials_path: str, lang: str = "en") -> str:
    desc = t(lang, "models_desc_tpl").format(
        models_path=escape(models_path),
        credentials_path=escape(credentials_path),
    )
    body = f"""<main class="lp">
<div class="lp-head"><div><div class="lp-eyebrow">{t(lang, "models_eyebrow")}</div><h1>{t(lang, "models_title")}</h1>
<p>{desc}</p></div></div>
<section class="lp-card"><h2>{t(lang, "models_list_title")}</h2><div style="overflow:auto"><table><thead><tr><th>{t(lang, "models_col_alias")}</th><th>{t(lang, "models_col_upstream")}</th><th>{t(lang, "models_col_protocols")}</th><th>{t(lang, "models_col_ctx")}</th><th>{t(lang, "models_col_parallel")}</th><th>{t(lang, "models_col_vision")}</th><th>{t(lang, "models_col_key")}</th><th></th></tr></thead><tbody id="rows"><tr><td colspan="8">{t(lang, "runs_loading")}</td></tr></tbody></table></div></section>
<section class="lp-card"><h2 id="formtitle">{t(lang, "models_form_add")}</h2><p class="lead">{t(lang, "models_form_lead")}</p>
<form id="form" onsubmit="return false"><div class="banner" id="banner"></div><div class="grid">
<label class="field">{t(lang, "models_field_alias")} <small>{t(lang, "models_field_alias_hint")}</small><input type="text" name="name" required placeholder="my-model"></label>
<label class="field">{t(lang, "models_field_upstream")} <small>{t(lang, "models_field_upstream_hint")}</small><input type="text" name="upstream_model" required placeholder="qwen3-32b"></label>
<label class="field full">{t(lang, "models_field_base")} <small>{t(lang, "models_field_base_hint")}</small><input type="url" name="api_base" placeholder="http://host:port/v1"></label>
<label class="field">{t(lang, "models_field_input")} <small>{t(lang, "models_field_input_hint")}</small><input type="number" name="max_input_tokens" placeholder="262144" value="262144"></label>
<label class="field">{t(lang, "models_field_output")} <small>{t(lang, "models_field_output_hint")}</small><input type="number" name="max_output_tokens" placeholder="131072" value="131072"></label>
<label class="field">{t(lang, "models_field_parallel")} <small>{t(lang, "models_field_parallel_hint")}</small><input type="number" name="max_parallel_requests" placeholder="64" value="64"></label>
<label class="field">{t(lang, "models_field_key")} <small>{t(lang, "models_field_key_hint")}</small><input type="password" name="api_key" autocomplete="new-password"></label>
<label class="field">{t(lang, "models_field_stops")} <small>{t(lang, "models_field_stops_hint")}</small><textarea name="provider_stop_sequences" class="compact" rows="1" placeholder="&lt;|endofassistant|&gt;"></textarea></label>
<label class="field">{t(lang, "models_field_key_env")} <small>{t(lang, "models_field_key_env_hint")}</small><input type="text" name="key_env" placeholder="OPENAI_API_KEY"></label>
<div class="field full">{t(lang, "models_field_protocols")}<div class="chips"><label class="chip-opt"><input type="checkbox" name="endpoint" value="/v1/messages" checked>{t(lang, "models_proto_anthropic")}</label><label class="chip-opt"><input type="checkbox" name="endpoint" value="/v1/chat/completions" checked>{t(lang, "models_proto_openai")}</label><label class="chip-opt"><input type="checkbox" name="endpoint" value="/v1/responses" checked>{t(lang, "models_proto_responses")}</label></div></div>
<div class="field full">{t(lang, "models_field_caps")}<div class="chips"><label class="chip-opt"><input type="checkbox" name="supports_vision" checked>{t(lang, "models_cap_vision")}</label><label class="chip-opt"><input type="checkbox" name="send_reasoning_content" checked>{t(lang, "models_cap_reasoning")}</label><label class="chip-opt"><input type="checkbox" name="disable_thinking">{t(lang, "models_cap_no_thinking")}</label></div></div>
<div class="full"><button type="button" id="save">{t(lang, "models_btn_add")}</button> <button type="button" class="secondary" id="testDraft">{t(lang, "models_btn_test")}</button> <button type="button" class="secondary" id="stop" style="display:none">{t(lang, "models_btn_cancel")}</button><div class="msg" id="msg"></div></div>
</div></form></section>
</main>"""
    return page(t(lang, "models_title"), "models", body, lang=lang, i18n_keys=MODELS_I18N_KEYS, style=MODELS_STYLE, script=MODELS_SCRIPT)
