"""Bilingual (EN/ZH) Evaluation Board HTML renderer using the internal evaluation_assets CSS & JS."""

from __future__ import annotations

from pathlib import Path

from ..i18n import normalize_lang
from ..shell import LANG_SCRIPT, SHELL_STYLE, THEME_SCRIPT, header

_ASSETS = Path(__file__).resolve().parent / "assets"

_TEXT: dict[str, dict[str, str]] = {
    "en": {
        "html_lang": "en",
        "title": "Evaluation Board",
        "eyebrow": "EVALUATION WORKSPACE",
        "heading": "Evaluation Board",
        "desc": "Compare task progress, scores, and model performance across experiments in one unified view.",
        "loading_short": "Loading…",
        "refresh": "Refresh",
        "manage_experiments": "Manage Experiments",
        "summary_aria": "Current evaluation scope",
        "sum_exps": "Loaded Experiments",
        "sum_tasks": "Tasks",
        "sum_models": "Models",
        "sum_harnesses": "Harnesses",
        "sum_running": "Running",
        "sum_ended": "Ended",
        "results_aria": "Evaluation results",
        "views_aria": "Evaluation views",
        "tab_matrix": "Evaluation Matrix",
        "tab_leaderboard": "Model Leaderboard",
        "tab_accounting": "Run Statistics",
        "auto_refresh": "Auto refresh",
        "show_hidden": "Show excluded",
        "manage_tm": "Manage Tasks & Models",
        "export_csv": "Export CSV",
        "export_csv_title": "Export the currently filtered evaluation matrix with local trial directory paths",
        "filters_aria": "Filter evaluation table",
        "filter_task": "Task",
        "filter_task_ph": "Search task name…",
        "filter_author": "Submitter",
        "filter_model": "Model",
        "filter_harness": "Harness",
        "filter_experiment": "Experiment",
        "all": "All",
        "clear_filters": "Clear filters",
        "loaded_exps_zero": "0 experiments loaded",
        "loaded_exps_aria": "Loaded experiments",
        "legend_aria": "Harness color legend",
        "loading_title": "Loading evaluation data",
        "loading_desc": "Experiments and display settings are loading together.",
        "empty_title": "Start with an experiment group",
        "empty_desc": "Select experiment groups to display; tasks, models, and harnesses align automatically.",
        "matrix_scroll_aria": "Task by model evaluation matrix",
        "matrix_caption": "Rows are tasks, columns are models, and cards are harnesses.",
        "matrix_note": "Real time and world time progress are shown separately; world budget is DDL minus world start.",
        "ranking_title": "Model Performance",
        "ranking_scroll_aria": "Model leaderboard",
        "ranking_caption": "Average model score and resource consumption.",
        "col_rank": "Rank",
        "col_model": "Model",
        "col_score": "Avg Score",
        "col_tokens": "Avg Tokens",
        "col_world_time": "Avg World Time",
        "col_world_money": "Avg In-World Spend",
        "col_world_money_title": "Mean net simulated in-world spend (not model API cost)",
        "col_api_cost": "Avg Model Cost (API)",
        "col_api_cost_title": "Model API cost (not simulated in-world money)",
        "ranking_note": "Hidden tasks and models are excluded from rankings. Each slot uses only the latest run; unscored or missing metrics are never treated as zero. Model API cost counts only the primary agent; retry overhead is listed separately in Run Statistics (* indicates incomplete records excluded from means). Simulated spend tracks net in-world transactions per currency.",
        "accounting_title": "Run Statistics & Retry Overhead",
        "accounting_note": "Covers all attempts in loaded experiments (including hidden tasks/models). Latest attempts may overlap with first or retry cohorts; totals deduplicate actual attempts. Model cost and tokens count only the primary agent.",
        "dlg_import_title": "Manage Experiments",
        "dlg_import_desc": "Check to include on the board, uncheck to remove; underlying experiment and trial data are never deleted.",
        "dlg_import_close": "Close manage experiments",
        "dlg_import_search_label": "Search experiment name",
        "dlg_import_search_ph": "Search experiments…",
        "dlg_import_batch": "Bulk actions on filtered list",
        "select_all": "Select all",
        "select_none": "Clear all",
        "dlg_import_sel_none": "No experiments selected",
        "cancel": "Cancel",
        "save_selection": "Save Selection",
        "dlg_manage_title": "Manage Tasks & Models",
        "dlg_manage_desc": "Uncheck to exclude from display and statistics; original data are preserved.",
        "dlg_manage_close": "Close manage tasks and models",
        "tasks": "Tasks",
        "models": "Models",
        "restore_all": "Restore all",
        "dlg_manage_scope_note": "Saved in local platform state",
        "save_scope": "Save Display Scope",
    },
    "zh": {
        "html_lang": "zh-CN",
        "title": "评测看板",
        "eyebrow": "EVALUATION WORKSPACE",
        "heading": "评测看板",
        "desc": "把不同实验放在同一张表里，比较任务进展与模型表现。",
        "loading_short": "正在载入",
        "refresh": "刷新数据",
        "manage_experiments": "管理实验组",
        "summary_aria": "当前评测范围",
        "sum_exps": "已载入实验",
        "sum_tasks": "纳入任务",
        "sum_models": "纳入模型",
        "sum_harnesses": "纳入 Harness",
        "sum_running": "运行中",
        "sum_ended": "已结束",
        "results_aria": "评测结果",
        "views_aria": "评测视图",
        "tab_matrix": "评测矩阵",
        "tab_leaderboard": "模型排行榜",
        "tab_accounting": "运行统计",
        "auto_refresh": "自动刷新",
        "show_hidden": "显示已排除项",
        "manage_tm": "管理任务与模型",
        "export_csv": "导出 CSV",
        "export_csv_title": "导出当前筛选后的评测矩阵；每格为该 Trial 在本机上的物理路径",
        "filters_aria": "筛选评测表格",
        "filter_task": "任务",
        "filter_task_ph": "搜索任务名…",
        "filter_author": "任务提交者",
        "filter_model": "模型",
        "filter_harness": "Harness",
        "filter_experiment": "实验组",
        "all": "全部",
        "clear_filters": "清除筛选",
        "loaded_exps_zero": "已载入 0 个实验组",
        "loaded_exps_aria": "已载入的实验组",
        "legend_aria": "Harness 颜色图例",
        "loading_title": "正在读取评测数据",
        "loading_desc": "实验与显示设置会一起载入。",
        "empty_title": "从一个实验组开始",
        "empty_desc": "勾选要展示的实验组，任务、模型与 harness 会自动对齐。",
        "matrix_scroll_aria": "任务与模型评测矩阵，自动适配宽度，空间不足时可横向滚动",
        "matrix_caption": "行表示任务，列表示模型，各子单元格表示 harness。",
        "matrix_note": "现实与世界时间分别显示进度；世界总预算为 DDL 减去开场时间。",
        "ranking_title": "模型表现",
        "ranking_scroll_aria": "模型排行榜，可横向滚动",
        "ranking_caption": "模型平均得分与平均消耗。",
        "col_rank": "排名",
        "col_model": "模型",
        "col_score": "平均得分",
        "col_tokens": "平均 Token",
        "col_world_time": "平均世界时长",
        "col_world_money": "平均模拟资金支出",
        "col_world_money_title": "世界内（虚拟）资金的平均净支出；非模型花费",
        "col_api_cost": "平均模型花费（API）",
        "col_api_cost_title": "模型 API 花费，非世界内资金",
        "ranking_note": "隐藏的任务与模型不参与排行榜。每个子单元格只使用最新运行；未评分和缺失指标不按零值计算。模型花费仅计主 Agent，均值使用最新已结算尝试的完整用量和单价；未设置单价显示未知，已确认零用量或零价可计 0。重试费用在运行统计中单列，* 表示有不完整记录未计入均值。模拟资金是世界内交易的净支出（付出 − 退款，不含待付与购物车），只统计最新尝试、只平均完整记录，币种分开显示。",
        "accounting_title": "运行统计与重试开销",
        "accounting_note": "覆盖已载入实验的全部运行，包含隐藏的任务与模型，不受筛选影响。最新尝试可能属于首轮或重试，两行有交集；总计按实际尝试去重。模型费用与 Token 仅计主 Agent。筛选“实验组”时只显示所选实验组。",
        "dlg_import_title": "管理实验组",
        "dlg_import_desc": "勾选添加，取消勾选移出看板；保存后统一生效，实验和运行数据保留。",
        "dlg_import_close": "关闭管理实验组",
        "dlg_import_search_label": "搜索实验名称",
        "dlg_import_search_ph": "搜索实验组…",
        "dlg_import_batch": "批量操作当前搜索结果",
        "select_all": "全选",
        "select_none": "取消全选",
        "dlg_import_sel_none": "尚未选择实验",
        "cancel": "取消",
        "save_selection": "保存选择",
        "dlg_manage_title": "管理任务与模型",
        "dlg_manage_desc": "取消勾选后会排除展示与统计，原始实验数据保留。",
        "dlg_manage_close": "关闭管理任务与模型",
        "tasks": "任务",
        "models": "模型",
        "restore_all": "全部恢复",
        "dlg_manage_scope_note": "设置保存在本机平台状态中",
        "save_scope": "保存显示范围",
    },
}


def evaluation_page(lang: str = "en") -> str:
    norm = normalize_lang(lang) or "en"
    s = _TEXT[norm]
    style = (_ASSETS / "style.css").read_text(encoding="utf-8")
    script = (_ASSETS / "page.js").read_text(encoding="utf-8")
    return f"""<!doctype html>
<html lang="{s['html_lang']}" data-lang="{norm}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{s['title']} · LifeWorld</title>
  {THEME_SCRIPT}
  {LANG_SCRIPT}
  <style>{SHELL_STYLE}
{style}</style>
</head>
<body data-workspace="evaluate">
{header("evaluate", norm, root_prefix="")}
<main class="ev-workspace">
  <section class="ev-heading" aria-labelledby="evaluation-title">
    <div>
      <p class="ev-eyebrow">{s['eyebrow']}</p>
      <h1 id="evaluation-title">{s['heading']}</h1>
      <p class="ev-description">{s['desc']}</p>
    </div>
    <div class="ev-heading-actions">
      <span id="ev-updated" class="ev-updated" aria-live="polite">{s['loading_short']}</span>
      <button id="ev-refresh" type="button" class="ev-button">{s['refresh']}</button>
      <button id="ev-import" type="button" class="ev-button ev-primary">{s['manage_experiments']}</button>
    </div>
  </section>

  <section class="ev-summary" aria-label="{s['summary_aria']}">
    <div><span class="ev-summary-label">{s['sum_exps']}</span><strong id="ev-experiment-count">—</strong></div>
    <div><span class="ev-summary-label">{s['sum_tasks']}</span><strong id="ev-task-count">—</strong></div>
    <div><span class="ev-summary-label">{s['sum_models']}</span><strong id="ev-model-count">—</strong></div>
    <div><span class="ev-summary-label">{s['sum_harnesses']}</span><strong id="ev-harness-count">—</strong></div>
    <div><span class="ev-summary-label">{s['sum_running']}</span><strong id="ev-running-count">—</strong></div>
    <div><span class="ev-summary-label">{s['sum_ended']}</span><strong id="ev-ended-count">—</strong></div>
  </section>

  <section class="ev-panel" aria-label="{s['results_aria']}">
    <div class="ev-toolbar">
      <div class="ev-tabs" role="tablist" aria-label="{s['views_aria']}">
        <button id="ev-tab-matrix" type="button" role="tab" aria-selected="true" aria-controls="ev-matrix-panel" class="ev-tab">{s['tab_matrix']}</button>
        <button id="ev-tab-leaderboard" type="button" role="tab" aria-selected="false" aria-controls="ev-leaderboard-panel" class="ev-tab" tabindex="-1">{s['tab_leaderboard']}</button>
        <button id="ev-tab-accounting" type="button" role="tab" aria-selected="false" aria-controls="ev-accounting-panel" class="ev-tab" tabindex="-1">{s['tab_accounting']}</button>
      </div>
      <div class="ev-toolbar-options">
        <label class="ev-toggle"><input id="ev-auto" type="checkbox" checked>{s['auto_refresh']}</label>
        <label class="ev-toggle"><input id="ev-show-hidden" type="checkbox">{s['show_hidden']}</label>
        <button id="ev-manage" type="button" class="ev-button ev-small">{s['manage_tm']}</button>
        <button id="ev-export" type="button" class="ev-button ev-small" title="{s['export_csv_title']}">{s['export_csv']}</button>
      </div>
    </div>
    <div id="ev-filters" class="ev-filters" role="search" aria-label="{s['filters_aria']}">
      <label class="ev-filter"><span>{s['filter_task']}</span><input id="ev-filter-task" type="search" placeholder="{s['filter_task_ph']}" autocomplete="off"></label>
      <details class="ev-multi" data-filter="author"><summary><span>{s['filter_author']}</span><span class="ev-multi-count" data-filter-count="author">{s['all']}</span></summary><div class="ev-multi-list" id="ev-filter-author" role="group"></div></details>
      <details class="ev-multi" data-filter="model"><summary><span>{s['filter_model']}</span><span class="ev-multi-count" data-filter-count="model">{s['all']}</span></summary><div class="ev-multi-list" id="ev-filter-model" role="group"></div></details>
      <details class="ev-multi" data-filter="harness"><summary><span>{s['filter_harness']}</span><span class="ev-multi-count" data-filter-count="harness">{s['all']}</span></summary><div class="ev-multi-list" id="ev-filter-harness" role="group"></div></details>
      <details class="ev-multi" data-filter="experiment"><summary><span>{s['filter_experiment']}</span><span class="ev-multi-count" data-filter-count="experiment">{s['all']}</span></summary><div class="ev-multi-list" id="ev-filter-experiment" role="group"></div></details>
      <button id="ev-filter-clear" type="button" class="ev-text-button">{s['clear_filters']}</button>
      <span id="ev-filter-status" class="ev-updated" aria-live="polite"></span>
    </div>
    <div id="ev-error" class="ev-error" role="alert" hidden></div>
    <div class="ev-context">
      <details id="ev-experiments-fold" class="ev-experiments-fold" open>
        <summary id="ev-experiments-summary">{s['loaded_exps_zero']}</summary>
        <div id="ev-loaded-experiments" class="ev-chips" aria-label="{s['loaded_exps_aria']}"></div>
      </details>
      <div id="ev-legend" class="ev-legend" aria-label="{s['legend_aria']}"></div>
    </div>
    <div id="ev-loading" class="ev-empty" role="status"><span class="ev-spinner" aria-hidden="true"></span><h2>{s['loading_title']}</h2><p>{s['loading_desc']}</p></div>
    <div id="ev-empty" class="ev-empty" hidden><span class="ev-empty-mark" aria-hidden="true">▦</span><h2 id="ev-empty-title">{s['empty_title']}</h2><p id="ev-empty-description">{s['empty_desc']}</p><button id="ev-empty-action" type="button" class="ev-button ev-primary">{s['manage_experiments']}</button></div>
    <section id="ev-matrix-panel" role="tabpanel" aria-labelledby="ev-tab-matrix" hidden>
      <div class="ev-table-scroll" id="ev-matrix-scroll" tabindex="0" aria-label="{s['matrix_scroll_aria']}">
        <table class="ev-matrix" id="ev-matrix"><caption class="ev-sr-only">{s['matrix_caption']}</caption><thead id="ev-matrix-head"></thead><tbody id="ev-matrix-body"></tbody></table>
      </div>
      <p class="ev-footnote" id="ev-matrix-note">{s['matrix_note']}</p>
    </section>
    <section id="ev-leaderboard-panel" role="tabpanel" aria-labelledby="ev-tab-leaderboard" hidden>
      <div class="ev-ranking-heading"><h2>{s['ranking_title']}</h2><p id="ev-ranking-rule"></p></div>
      <div class="ev-table-scroll" tabindex="0" aria-label="{s['ranking_scroll_aria']}">
        <table class="ev-ranking"><caption class="ev-sr-only">{s['ranking_caption']}</caption><thead><tr><th scope="col">{s['col_rank']}</th><th scope="col">{s['col_model']}</th><th scope="col">{s['col_score']}</th><th scope="col">{s['col_tokens']}</th><th scope="col">{s['col_world_time']}</th><th scope="col" title="{s['col_world_money_title']}">{s['col_world_money']}</th><th scope="col" title="{s['col_api_cost_title']}">{s['col_api_cost']}</th></tr></thead><tbody id="ev-ranking-body"></tbody></table>
      </div>
      <p class="ev-footnote" id="ev-ranking-note">{s['ranking_note']}</p>
    </section>
    <section id="ev-accounting-panel" class="ev-accounting" role="tabpanel" aria-labelledby="ev-tab-accounting" hidden>
      <div class="ev-ranking-heading"><h2>{s['accounting_title']}</h2></div>
      <p class="ev-accounting-note">{s['accounting_note']}</p>
      <div id="ev-accounting"></div>
    </section>
  </section>
</main>

<dialog id="ev-import-dialog" class="ev-dialog" aria-labelledby="ev-import-title">
  <div class="ev-dialog-heading"><div><h2 id="ev-import-title">{s['dlg_import_title']}</h2><p>{s['dlg_import_desc']}</p></div><button type="button" class="ev-icon-button" data-close-dialog="ev-import-dialog" aria-label="{s['dlg_import_close']}">×</button></div>
  <label class="ev-search-label" for="ev-experiment-search">{s['dlg_import_search_label']}</label><input id="ev-experiment-search" class="ev-search" type="search" placeholder="{s['dlg_import_search_ph']}" autocomplete="off">
  <div class="ev-list-heading"><span>{s['dlg_import_batch']}</span><div><button id="ev-import-select-all" type="button" class="ev-text-button">{s['select_all']}</button> <button id="ev-import-clear" type="button" class="ev-text-button">{s['select_none']}</button></div></div>
  <div id="ev-import-error" class="ev-error" role="alert" hidden></div>
  <div id="ev-experiment-list" class="ev-choice-list" aria-live="polite"></div>
  <div class="ev-dialog-footer"><span id="ev-import-selection">{s['dlg_import_sel_none']}</span><div><button type="button" class="ev-button" data-close-dialog="ev-import-dialog">{s['cancel']}</button><button id="ev-import-submit" type="button" class="ev-button ev-primary" disabled>{s['save_selection']}</button></div></div>
</dialog>

<dialog id="ev-manage-dialog" class="ev-dialog ev-manage-dialog" aria-labelledby="ev-manage-title">
  <div class="ev-dialog-heading"><div><h2 id="ev-manage-title">{s['dlg_manage_title']}</h2><p>{s['dlg_manage_desc']}</p></div><button type="button" class="ev-icon-button" data-close-dialog="ev-manage-dialog" aria-label="{s['dlg_manage_close']}">×</button></div>
  <div class="ev-manage-columns"><section><div class="ev-list-heading"><h3>{s['tasks']}</h3><button id="ev-restore-tasks" type="button" class="ev-text-button">{s['restore_all']}</button></div><div id="ev-manage-tasks" class="ev-choice-list"></div></section><section><div class="ev-list-heading"><h3>{s['models']}</h3><button id="ev-restore-models" type="button" class="ev-text-button">{s['restore_all']}</button></div><div id="ev-manage-models" class="ev-choice-list"></div></section></div>
  <div id="ev-manage-error" class="ev-error" role="alert" hidden></div>
  <div class="ev-dialog-footer"><span>{s['dlg_manage_scope_note']}</span><div><button type="button" class="ev-button" data-close-dialog="ev-manage-dialog">{s['cancel']}</button><button id="ev-manage-submit" type="button" class="ev-button ev-primary">{s['save_scope']}</button></div></div>
</dialog>
<div id="ev-announcement" class="ev-sr-only" role="status" aria-live="polite"></div>
<script>const BASE = location.pathname.replace(/\\/evaluate\\/?$/, '');
{script}</script>
</body>
</html>"""
