(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const finite = value => typeof value === 'number' && Number.isFinite(value);
  // Display observations belong to one immutable trial, never to its matrix slot.
  // Keep the server snapshot unchanged: rankings still use measured metrics only.
  const observedTimes = new Map();
  const trialCards = new Map();
  const trialDetails = new WeakMap();
  const selectedBoardAttempts = new Map();
  let matrixLayout = '', experimentLayout = '';
  let detailAnchor = null, detailPinned = false, detailOpenTimer, detailCloseTimer;
  let actionMenuAnchor = null, actionMenuCard = null;
  let detailPointer = {x: -1, y: -1}, dismissedHoverPoint = null;
  let restoringDetailFocus = false;
  const VIEWS = ['matrix', 'leaderboard', 'accounting'];
  const viewFromHash = () => VIEWS.includes(location.hash.slice(1)) ? location.hash.slice(1) : 'matrix';
  const FILTER_KEYS = ['author', 'model', 'harness', 'experiment'];
  const FOLD_KEY = 'lifeworld.evaluation.experimentsOpen';
  function readFilters() {
    const query = new URLSearchParams(location.search);
    const filters = {task: query.get('task') || ''};
    for (const key of FILTER_KEYS) filters[key] = new Set(query.getAll(key).filter(Boolean));
    return filters;
  }
  const state = {
    snapshot: null, catalog: [], selectedExperiments: new Set(),
    experimentBaseline: new Set(), experimentDraftRevision: null, catalogLoading: false,
    refreshing: false, refreshTask: null, refreshQueued: false, mutating: false, generation: 0,
    view: viewFromHash(), filters: readFilters(), view_snapshot: null,
  };
  const harnessClasses = new Map([
    ['claude-code', 'ev-harness-claude-code'], ['codex', 'ev-harness-codex'],
    ['opencode', 'ev-harness-opencode'], ['openhands-sdk', 'ev-harness-openhands-sdk'],
    ['openclaw', 'ev-harness-openclaw'], ['dsh', 'ev-harness-dsh'],
  ]);
  const IS_ZH = document.documentElement.getAttribute('data-lang') === 'zh';
  const tr = (zh, en) => IS_ZH ? zh : en;
  const LOC = IS_ZH ? 'zh-CN' : 'en-US';
  const statusLabels = IS_ZH ? {
    queued: '排队中', provisioning: '准备环境', running: '运行中', verifying: '评分中',
    scored: '已评分', unscored: '已结束 · 未评分', failed: '报错', stopped: '已停止', completed: '已结束', unknown: '状态未知',
  } : {
    queued: 'Queued', provisioning: 'Provisioning', running: 'Running', verifying: 'Verifying',
    scored: 'Scored', unscored: 'Ended · Unscored', failed: 'Failed', stopped: 'Stopped', completed: 'Ended', unknown: 'Unknown',
  };

  function unscoredCompletion(trial) {
    return ['completed', 'failed'].includes(trial.state)
      && trial.execution_status === 'UNSCORED'
      && trial.execution_has_error !== true
      && trial.score === null
      && Array.isArray(trial.termination_reasons) && trial.termination_reasons.length === 0;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // Metric refreshes update existing nodes so focus, selection, scroll anchors
  // and progress bars survive. Only used for content with no JS event handlers.
  function syncNode(current, next) {
    if (current.nodeType !== next.nodeType || current.nodeName !== next.nodeName) {
      current.replaceWith(next);
      return next;
    }
    if (current.nodeType === Node.TEXT_NODE) {
      if (current.nodeValue !== next.nodeValue) current.nodeValue = next.nodeValue;
      return current;
    }
    for (const attribute of [...current.attributes]) {
      if (!next.hasAttribute(attribute.name)) current.removeAttribute(attribute.name);
    }
    for (const attribute of next.attributes) {
      if (current.getAttribute(attribute.name) !== attribute.value) current.setAttribute(attribute.name, attribute.value);
    }
    syncChildren(current, next);
    if (current.nodeName === 'SELECT' && current.value !== next.value) current.value = next.value;
    return current;
  }

  function syncChildren(current, next) {
    const children = [...next.childNodes];
    for (const [index, child] of children.entries()) {
      const old = current.childNodes[index];
      if (old) syncNode(old, child);
      else current.append(child);
    }
    while (current.childNodes.length > children.length) current.lastChild.remove();
  }

  function duration(value) {
    if (!finite(value) || value < 0) return tr('未提供', 'N/A');
    const seconds = Math.floor(value), days = Math.floor(seconds / 86400);
    const hours = Math.floor(seconds % 86400 / 3600), minutes = Math.floor(seconds % 3600 / 60);
    if (IS_ZH) {
      if (days) return `${days}天 ${hours}时${minutes ? ` ${minutes}分` : ''}`;
      if (hours) return `${hours}时 ${minutes}分`;
      if (minutes) return `${minutes}分 ${seconds % 60}秒`;
      return `${seconds}秒`;
    }
    if (days) return `${days}d ${hours}h${minutes ? ` ${minutes}m` : ''}`;
    if (hours) return `${hours}h ${minutes}m`;
    if (minutes) return `${minutes}m ${seconds % 60}s`;
    return `${seconds}s`;
  }

  function budgetLabel(value) {
    return finite(value) && value > 0 && value % 3600 === 0 ? (IS_ZH ? `${value / 3600}小时` : `${value / 3600}h`) : duration(value);
  }

  function recordedTime(trial, key) {
    let previous = observedTimes.get(trial.id);
    if (!previous) { previous = {}; observedTimes.set(trial.id, previous); }
    const value = trial[key];
    if (finite(value) && value >= 0) {
      previous[key] = value;
      return {value, estimated: key === 'world_elapsed_seconds' && trial.world_elapsed_is_lower_bound === true};
    }
    return {value: previous[key] ?? null, estimated: finite(previous[key])};
  }

  function fitMatrix() {
    const matrix = $('ev-matrix'), panel = $('ev-matrix-scroll');
    const columns = Number(matrix.dataset.models) || 1;
    // Compress whitespace first. Stop at readable cards; additional rows always
    // extend the document, and additional columns alone may scroll sideways.
    const width = panel.clientWidth;
    if (!width) return;
    // Page scrolling and refreshed row heights must not change column density.
    const density = Math.max(.85, Math.min(1, (width - 190) / (360 * columns)));
    const axis = Math.round(190 * density);
    const minimum = Math.round(300 * density);
    matrix.style.setProperty('--axis-width', axis + 'px');
    matrix.style.setProperty('--cell-width', Math.max(minimum, Math.min(360, (width - axis) / columns)) + 'px');
    matrix.classList.toggle('ev-compact', density < .98);
  }

  function score(value) {
    return finite(value) ? `${(value * 100).toFixed(1)} / 100` : tr('未提供', 'N/A');
  }

  function money(value) {
    if (!value || !finite(value.amount) || typeof value.currency !== 'string' || !value.currency) return tr('未提供', 'N/A');
    return `${value.amount.toLocaleString('zh-CN', {maximumFractionDigits: 2})} ${value.currency}`;
  }

  // Simulated in-world money the agent moved after handoff (bookings, orders,
  // refunds inside LifeWorld). Never model/API spend; currencies never mixed.
  const worldMoneyNote = '模拟资金 = 世界内（虚拟）交易，非模型 API 花费；仅统计最新一次尝试，重试的世界已丢弃，其支出不计。';

  function yuan(value, currency) {
    if (!finite(value)) return '';
    const symbol = currency === 'CNY' ? '¥' : '';
    return `${symbol}${value.toLocaleString('zh-CN', {minimumFractionDigits: 0, maximumFractionDigits: 2})}${symbol ? '' : ` ${currency}`}`;
  }

  function worldMoneyAmounts(list, key) {
    if (!Array.isArray(list)) return '';
    return list.filter(item => item && typeof item.currency === 'string' && finite(item[key]))
      .map(item => yuan(item[key], item.currency)).join(' / ');
  }

  // A trial: net spend of the latest attempt, with pending/cart hints.
  function worldMoneyText(detail) {
    if (!detail || typeof detail !== 'object') return tr('未统计', 'N/A');
    const recorded = worldMoneyAmounts(detail.amounts, 'net');
    if (!detail.complete) return recorded ? `${recorded}（部分记录）` : '未完整统计';
    const net = recorded || '¥0';
    const pending = worldMoneyAmounts((detail.amounts || []).filter(item => item.pending), 'pending');
    return pending ? `${net} · 待付 ${pending}` : net;
  }

  function worldMoneyDetail(detail) {
    if (!detail || typeof detail !== 'object') return `尚无 world-money.json\n${worldMoneyNote}`;
    const lines = [];
    for (const item of detail.amounts || []) {
      lines.push(`${item.currency}：净支出 ${yuan(item.net, item.currency)}（付出 ${yuan(item.spent, item.currency)}，退款 ${yuan(item.refunded, item.currency)}，${item.count} 笔）`);
      if (item.pending) lines.push(`  未结/现场付或冻结：${yuan(item.pending, item.currency)}`);
      if (item.cart) lines.push(`  购物车未下单：${yuan(item.cart, item.currency)}`);
      if (item.received) lines.push(`  收入：${yuan(item.received, item.currency)}`);
    }
    if (!lines.length) lines.push(detail.complete ? '交接后无资金变动' : '尚无完整资金记录');
    const payees = (detail.by_payee || []).map(item => `· ${item.payee}：${yuan(item.net, item.currency)}${item.pending ? `（待付 ${yuan(item.pending, item.currency)}）` : ''}${item.cart ? `（购物车 ${yuan(item.cart, item.currency)}）` : ''}`);
    if (payees.length) lines.push('按收款方：', ...payees);
    if (!detail.complete) lines.push(`统计不完整（不计入均值）：${(detail.incomplete_reasons || []).join('；') || '原因未知'}`);
    if (detail.handoff_at) lines.push(`起算：交接时刻 ${detail.handoff_at}`);
    lines.push(worldMoneyNote);
    return lines.join('\n');
  }

  // Aggregates (experiment, summary, leaderboard) count complete trials only.
  function worldMoneySummaryText(summary, key = 'net') {
    if (!summary || typeof summary !== 'object') return tr('未统计', 'N/A');
    const value = worldMoneyAmounts(summary.amounts, key === 'mean' ? 'amount' : key);
    if (!summary.complete_trials) return summary.incomplete_trials ? tr('未完整', 'Incomplete') : tr('未统计', 'N/A');
    const partial = summary.incomplete_trials || summary.missing_trials;
    return `${value || '¥0'}${partial ? '*' : ''}`;
  }

  function worldMoneySummaryDetail(summary, title) {
    if (!summary || typeof summary !== 'object') return `${title}\n${worldMoneyNote}`;
    const lines = [title];
    for (const item of summary.amounts || []) {
      lines.push(finite(item.amount) ? `${item.currency}：平均净支出 ${yuan(item.amount, item.currency)}`
        : `${item.currency}：净支出 ${yuan(item.net, item.currency)}（付出 ${yuan(item.spent, item.currency)}，退款 ${yuan(item.refunded, item.currency)}，待付 ${yuan(item.pending, item.currency)}）`);
    }
    lines.push(`完整 ${summary.complete_trials ?? 0}，不完整 ${summary.incomplete_trials ?? 0}，未统计 ${summary.missing_trials ?? 0}（* 表示有记录未计入）`);
    lines.push(worldMoneyNote);
    return lines.join('\n');
  }

  // Evaluated agent's model spend. Partial values are lower bounds of
  // priced, measured usage; currencies are listed separately, never added.

  function amounts(list, digits = 4) {
    if (!Array.isArray(list)) return '';
    return list.filter(item => item && finite(item.amount) && typeof item.currency === 'string' && item.currency)
      .map(item => `${item.amount.toLocaleString('zh-CN', {maximumFractionDigits: digits})} ${item.currency}`).join(' / ');
  }

  function costText(cost, digits = 4) {
    if (!cost || typeof cost !== 'object') return tr('未提供', 'N/A');
    const value = amounts(cost.amounts, digits);
    if (cost.complete) return value || '0';
    if (value) return `≥ ${value}`;
    return cost.status === 'unpriced' ? tr('未定价', 'Unpriced') : tr('未提供', 'N/A');
  }

  function costDetail(cost) {
    if (!cost || typeof cost !== 'object') return '无模型用量记录';
    const lines = ['仅计主 Agent 的模型用量；缺少单价为未知，已确认零用量或零价可计 0'];
    if (cost.unpriced_models?.length) lines.push(`缺少适用单价：${cost.unpriced_models.join('、')}`);
    if (cost.usage_incomplete) lines.push('用量统计不完整，金额为下限');
    if (cost.missing_ledgers) lines.push(`${cost.missing_ledgers} 次尝试缺少用量记录`);
    if (Number.isInteger(cost.attempts) && cost.attempts > 1) lines.push(`共 ${cost.attempts} 次尝试`);
    return lines.join('\n');
  }

  function meanCostText(mean) {
    if (!mean || typeof mean !== 'object') return tr('未提供', 'N/A');
    const value = amounts(mean.amounts);
    if (!value) return mean.incomplete_trials ? tr('未完整', 'Incomplete') : tr('未提供', 'N/A');
    return mean.incomplete_trials ? `${value}*` : value;
  }

  function requestError(error, target = 'ev-error') {
    const node = $(target);
    node.textContent = error instanceof Error ? error.message : String(error);
    node.hidden = false;
  }

  function clearError(target = 'ev-error') {
    $(target).hidden = true;
    $(target).textContent = '';
  }

  async function api(path, options = {}) {
    const response = await fetch(BASE + path, {
      credentials: 'same-origin', cache: 'no-store', ...options,
      headers: {'Content-Type': 'application/json', ...options.headers},
    });
    let data;
    try { data = await response.json(); }
    catch (_) { throw new Error(tr('平台返回了无法读取的数据，请稍后刷新。', 'Platform returned unreadable data; please refresh.')); }
    if (!response.ok) {
      const detail = typeof data.detail === 'string' ? data.detail : typeof data.error === 'string' ? data.error : tr(`请求失败（${response.status}）`, `Request failed (${response.status})`);
      const error = new Error(response.status === 409 ? tr('看板已在另一个窗口更新。已重新载入最新设置，请重试本次操作。', 'Board was updated elsewhere. Reloaded latest settings; please retry.') : detail);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function setControls() {
    $('ev-refresh').disabled = state.refreshing || state.mutating;
    $('ev-import').disabled = !state.snapshot || state.mutating;
    $('ev-manage').disabled = !state.snapshot || state.mutating || !state.snapshot.tasks.length;
    $('ev-export').disabled = !state.view_snapshot?.cells.length;
    for (const button of document.querySelectorAll('[data-ev-mutation]')) button.disabled = state.mutating;
    $('ev-manage-submit').disabled = state.mutating;
    for (const input of $('ev-experiment-list').querySelectorAll('input')) input.disabled = state.mutating;
    updateImportSelection();
  }

  function refresh({force = false} = {}) {
    if (state.mutating || state.refreshing) { state.refreshQueued ||= force; return state.refreshTask; }
    state.refreshing = true;
    const generation = ++state.generation;
    setControls();
    const task = (async () => {
      try {
        const snapshot = await api('/api/evaluation');
        if (generation === state.generation && !state.mutating) {
          render(snapshot);
          clearError();
        }
      } catch (error) {
        if (generation === state.generation) requestError(error);
        if (!state.snapshot) {
          $('ev-loading').hidden = true;
          $('ev-updated').textContent = tr('载入失败，可重试', 'Load failed; retry');
        }
      } finally {
        state.refreshing = false;
        state.refreshTask = null;
        setControls();
        if (state.refreshQueued && !state.mutating) {
          state.refreshQueued = false;
          queueMicrotask(() => refresh());
        }
      }
    })();
    state.refreshTask = task;
    return task;
  }

  async function updateBoard(changes, errorTarget = 'ev-error') {
    if (state.mutating || !state.snapshot) return false;
    state.mutating = true;
    ++state.generation;
    clearError(errorTarget);
    setControls();
    let conflictError = null;
    try {
      const board = state.snapshot.board;
      const snapshot = await api('/api/evaluation', {
        method: 'PUT', body: JSON.stringify({
          revision: board.revision, experiment_ids: board.experiment_ids,
          hidden_task_ids: board.hidden_task_ids, hidden_model_ids: board.hidden_model_ids,
          ...changes,
        }),
      });
      render(snapshot);
      clearError();
      $('ev-announcement').textContent = tr('评测范围已更新。', 'Evaluation scope updated.');
      return true;
    } catch (error) {
      conflictError = error.status === 409 ? error : null;
      requestError(error, errorTarget);
      return false;
    } finally {
      state.mutating = false;
      setControls();
      if (conflictError) {
        state.refreshQueued = false;
        if (state.refreshTask) await state.refreshTask;
        await refresh({force: true});
        if ($('ev-manage-dialog').open) renderManage();
        if ($('ev-import-dialog').open) { resetExperimentDraft(); renderCatalog(); }
        requestError(conflictError, errorTarget);
      } else if (state.refreshQueued) { state.refreshQueued = false; refresh({force: true}); }
    }
  }

  function applyHarness(node, id) {
    node.classList.add(harnessClasses.get(id) || 'ev-harness-other');
    if (!harnessClasses.has(id)) {
      let hash = 0;
      for (const character of String(id)) hash = ((hash * 31) + character.codePointAt(0)) >>> 0;
      const hue = hash % 360;
      node.style.setProperty('--h-accent', `hsl(${hue} 35% 48%)`);
      node.style.setProperty('--h-bg', `color-mix(in srgb, hsl(${hue} 40% 65%) 12%, var(--lw-surface))`);
      node.style.setProperty('--h-border', `color-mix(in srgb, hsl(${hue} 35% 60%) 40%, var(--lw-border))`);
    }
  }

  function trialURL(value) {
    if (typeof value !== 'string' || !value.startsWith('/runs/') || /[\\\x00-\x20\x7f]/.test(value)) return null;
    try {
      const url = new URL(BASE + value, location.origin);
      if (url.origin !== location.origin) return null;
      return url.pathname + url.search + url.hash;
    } catch (_) { return null; }
  }

  function activeTrialForCell(cellKey, trial) {
    if (!trial) return null;
    const attempts = Array.isArray(trial.attempts) && trial.attempts.length ? trial.attempts : null;
    if (!attempts) return trial;
    const pinned = cellKey ? selectedBoardAttempts.get(cellKey) : null;
    if (pinned != null) {
      const found = attempts.find(item => item.attempt_index === pinned);
      if (found) return {...found, attempts, attempt_count: trial.attempt_count, total_cost: trial.total_cost};
    }
    return trial;
  }

  function makeTrial(harness, rawTrial, expanded = false, cellKey = '') {
    const trial = activeTrialForCell(cellKey, rawTrial);
    const card = el('article', expanded ? 'ev-trial ev-trial-expanded' : 'ev-trial');
    applyHarness(card, harness.id);
    card.dataset.harness = harness.id;
    if (cellKey) card.dataset.cellKey = cellKey;
    const header = el('div', 'ev-trial-header');
    const label = el('span', 'ev-harness-label');
    label.append(el('i', 'ev-swatch'), el('span', '', harness.label));
    header.append(label);
    card.append(header);
    if (!trial) {
      card.classList.add('ev-trial-empty');
      card.append(el('p', '', tr('暂无运行', 'No run')));
      return card;
    }
    card.dataset[expanded ? 'detailTrialId' : 'trialId'] = trial.id;
    const attempts = Array.isArray(rawTrial?.attempts) ? rawTrial.attempts : [];
    const latestAttIdx = attempts.length ? attempts[attempts.length - 1].attempt_index : trial.attempt_index;
    const isHistAttempt = attempts.length > 1 && trial.attempt_index !== latestAttIdx;
    if (attempts.length > 1) {
      const select = el('select', `ev-attempt-select${isHistAttempt ? ' ev-attempt-hist' : ''}`);
      select.dataset.cellKey = cellKey;
      select.setAttribute('aria-label', tr('切换运行轮次', 'Switch attempt'));
      for (const item of [...attempts].reverse()) {
        const isLatest = item.attempt_index === latestAttIdx;
        const text = expanded
          ? (isLatest ? tr(`第 ${item.attempt_index} 轮 (最新)`, `Attempt #${item.attempt_index} (Latest)`) : tr(`第 ${item.attempt_index} 轮`, `Attempt #${item.attempt_index}`))
          : `#${item.attempt_index}`;
        const opt = el('option', '', text);
        opt.value = String(item.attempt_index);
        if (item.attempt_index === trial.attempt_index) opt.selected = true;
        select.append(opt);
      }
      select.value = String(trial.attempt_index);
      select.title = isHistAttempt
        ? tr(`当前查看第 ${trial.attempt_index} 轮（最新为第 ${latestAttIdx} 轮）`, `Viewing attempt #${trial.attempt_index} (latest: #${latestAttIdx})`)
        : tr(`第 ${trial.attempt_index} 轮（最新）`, `Attempt #${trial.attempt_index} (Latest)`);
      header.append(select);
    } else if (Number.isInteger(trial.attempt_index) && trial.attempt_index >= 1) {
      const attempt = el('span', 'ev-attempt', expanded ? tr(`第 ${trial.attempt_index} 轮`, `Attempt #${trial.attempt_index}`) : `#${trial.attempt_index}`);
      attempt.title = tr(`第 ${trial.attempt_index} 轮`, `Attempt #${trial.attempt_index}`);
      header.append(attempt);
    }
    if (!expanded) {
      const gear = el('button', 'ev-gear-btn');
      gear.type = 'button';
      gear.dataset.cellKey = cellKey;
      gear.setAttribute('aria-label', tr(`${harness.label} 操作菜单`, `${harness.label} actions`));
      gear.setAttribute('aria-haspopup', 'menu');
      gear.setAttribute('aria-expanded', 'false');
      gear.setAttribute('aria-controls', 'ev-action-menu');
      gear.title = tr('操作：重试 / 仅重评 / 结束', 'Actions: Retry / Re-judge / Stop');
      gear.innerHTML = '<svg viewBox="0 0 16 16" width="13" height="13" fill="currentColor" aria-hidden="true"><path d="M9.405 1.05c-.413-1.4-2.397-1.4-2.81 0l-.1.34a1.464 1.464 0 0 1-2.105.872l-.31-.17c-1.283-.698-2.686.705-1.987 1.987l.169.311c.446.82.023 1.841-.872 2.105l-.34.1c-1.4.413-1.4 2.397 0 2.81l.34.1a1.464 1.464 0 0 1 .872 2.105l-.17.31c-.698 1.283.705 2.686 1.987 1.987l.311-.169a1.464 1.464 0 0 1 2.105.872l.1.34c.413 1.4 2.397 1.4 2.81 0l.1-.34a1.464 1.464 0 0 1 2.105-.872l.31.17c1.283.698 2.686-.705 1.987-1.987l-.169-.311a1.464 1.464 0 0 1 .872-2.105l.34-.1c1.4-.413 1.4-2.397 0-2.81l-.34-.1a1.464 1.464 0 0 1-.872-2.105l.17-.31c.698-1.283-.705-2.686-1.987-1.987l-.311.169a1.464 1.464 0 0 1-2.105-.872l-.1-.34zM8 10.93a2.929 2.929 0 1 1 0-5.86 2.929 2.929 0 0 1 0 5.858z"/></svg>';
      header.append(gear);
    }
    const url = trialURL(trial.url);
    const detail = el(url ? 'a' : 'div', 'ev-trial-link');
    if (url) {
      detail.href = url;
      detail.target = '_blank';
      detail.rel = 'noopener';
      detail.setAttribute('aria-label', `打开 ${harness.label} 运行详情，实验组 ${trial.experiment_name}`);
    }
    const budget = finite(trial.budget_seconds) && trial.budget_seconds > 0 ? trial.budget_seconds : null;
    const elapsedTime = recordedTime(trial, 'elapsed_seconds');
    const elapsed = elapsedTime.value;
    const elapsedLabel = duration(elapsed) + (elapsedTime.estimated ? '+' : '');
    const progress = el('div', 'ev-progress');
    progress.setAttribute('role', 'progressbar');
    progress.setAttribute('aria-label', '现实运行预算');
    progress.setAttribute('aria-valuemin', '0');
    progress.setAttribute('aria-valuemax', '100');
    const proportion = elapsed !== null && budget !== null ? Math.min(100, elapsed / budget * 100) : null;
    if (proportion !== null) progress.setAttribute('aria-valuenow', proportion.toFixed(1));
    progress.setAttribute('aria-valuetext', `${elapsedLabel} / ${budgetLabel(budget)}`);
    const fill = el('div', 'ev-progress-fill');
    fill.style.width = `${proportion ?? 0}%`;
    progress.append(fill);
    const progressLabel = el('div', 'ev-progress-label');
    const hostElapsed = el('span', 'ev-clock-value');
    hostElapsed.textContent = elapsedLabel;
    progressLabel.append(hostElapsed, el('span', '', `/ ${budgetLabel(budget)}`));
    progressLabel.title = elapsedTime.estimated ? '最新记录未提供耗时，沿用本 Trial 上一次记录；+ 表示至少已运行这么久' : trial.budget_source === 'evaluation_default' ? '采用评测默认的 10 小时现实运行预算' : '现实运行耗时 / 本次运行预算';
    const world = el('p', 'ev-world');
    const worldTime = recordedTime(trial, 'world_elapsed_seconds');
    const worldElapsed = finite(worldTime.value) ? duration(worldTime.value) + (worldTime.estimated ? '+' : '') : ['queued', 'provisioning'].includes(trial.status) ? '待开场' : '待时钟记录';
    const worldBudget = finite(trial.world_budget_seconds) && trial.world_budget_seconds > 0 ? trial.world_budget_seconds : null;
    const bounded = trial.world_budget_status === 'bounded' && worldBudget !== null;
    const worldLimit = trial.world_budget_status === 'unbounded' ? '无截止时间' : bounded ? duration(worldBudget) : trial.world_budget_status === 'invalid' ? '截止时间无效' : '待记录';
    const worldValue = el('span', 'ev-clock-value');
    worldValue.textContent = worldElapsed;
    world.append(worldValue, el('span', 'ev-world-limit', `/ ${worldLimit}`));
    world.title = (worldTime.estimated ? '最近一次可信记录；+ 表示世界可能已继续推进。' : '已记录的世界运行时长。') +
      (trial.world_observed_at ? `\n观测时间：${trial.world_observed_at}` : '') +
      (trial.world_started_at ? `\n世界开场：${trial.world_started_at}` : '') +
      (trial.world_deadline_at ? `\n世界 DDL：${trial.world_deadline_at}` : '') + '\n世界总预算 = DDL − 世界开场时间';
    const worldProgress = el('div', 'ev-progress ev-world-progress');
    worldProgress.setAttribute('role', 'progressbar');
    worldProgress.setAttribute('aria-label', '世界时间预算');
    worldProgress.setAttribute('aria-valuemin', '0');
    worldProgress.setAttribute('aria-valuemax', '100');
    worldProgress.setAttribute('aria-valuetext', `${worldElapsed} / ${worldLimit}`);
    const worldProportion = bounded && finite(worldTime.value) && worldTime.value >= 0 ? Math.max(0, Math.min(100, worldTime.value / worldBudget * 100)) : null;
    if (worldProportion !== null) worldProgress.setAttribute('aria-valuenow', worldProportion.toFixed(1));
    worldProgress.dataset.budget = trial.world_budget_status || 'pending';
    const worldFill = el('div', 'ev-progress-fill');
    worldFill.style.width = `${worldProportion ?? 0}%`;
    worldProgress.append(worldFill);
    const unscored = unscoredCompletion(trial);
    let displayStatus = unscored ? 'unscored' : trial.status;
    if (trial.rejudging === true) {
      displayStatus = 'verifying';
    } else if (!isHistAttempt && trial.runner_state === 'queued') {
      displayStatus = 'queued';
    } else if (!isHistAttempt && trial.runner_state === 'compiling') {
      displayStatus = 'provisioning';
    } else if (!isHistAttempt && trial.runner_state === 'running' && displayStatus !== 'running') {
      displayStatus = 'running';
    }
    const status = statusLabels[displayStatus] || statusLabels.unknown;
    const scored = finite(trial.score) && ['scored', 'failed'].includes(displayStatus);
    const statusText = scored ? `${status} · ${score(trial.score)}` : status;
    const statusNode = el('div', 'ev-state');
    statusNode.dataset.tone = displayStatus === 'failed' ? 'error' : displayStatus === 'scored' ? 'scored' : ['running', 'verifying'].includes(displayStatus) ? 'running' : 'other';
    statusNode.append(el('i', 'ev-status-dot'), el('span', '', statusText));
    const reasonCodes = new Set((trial.termination_reasons || []).map(item => item.code));
    if (displayStatus === 'scored') {
      const timeoutLabel = reasonCodes.has('world_deadline')
        ? tr('世界截止', 'World DDL')
        : reasonCodes.has('agent_timeout')
          ? tr('现实超时', 'Timeout')
          : '';
      if (timeoutLabel) statusNode.append(el('span', 'ev-timeout-tag', timeoutLabel));
    }
    if (trial.warnings?.length) statusNode.title = trial.warnings.join('\n');
    const outcome = el('div', 'ev-outcome');
    outcome.append(el('p', 'ev-business-outcome', unscored ? '业务结果：未评分' : trial.task_success === true ? '业务结果：已完成' : trial.task_success === false ? '业务结果：未完成' : trial.evaluation_valid === false ? '业务结果：评分无效' : '业务结果：未记录'));
    const endings = {world_deadline: '达到世界截止时间', agent_timeout: '达到现实运行时限'};
    const reasons = (trial.termination_reasons || []).map(item => endings[item.code] || item.code);
    const execution = reasons.length ? [...new Set(reasons)].join('；') : unscored || trial.execution_status === 'SCORED' ? '正常结束' : trial.execution_status || status;
    outcome.append(el('p', 'ev-execution-outcome', `运行结局：${execution}`));
    for (const line of outcome.children) line.title = line.textContent;
    outcome.title = '业务完成、评分和运行终止原因分别记录；达到时限不自动否定已完成的业务。';
    const spend = el('p', 'ev-cost');
    const completed = trial.state === 'completed' || unscored;
    spend.dataset.status = completed ? trial.cost?.status || 'unavailable' : 'unavailable';
    spend.append(el('span', 'ev-clock-kind', tr('模型花费', 'API Cost')), el('span', 'ev-cost-value', completed ? costText(trial.cost) : tr('未纳入完成口径', 'Excluded')));
    spend.title = completed
      ? `模型 API 花费（非世界内资金），当前已收尾尝试，不代表业务成功；历史重试计入实验总费用\n${costDetail(trial.cost)}`
      : '此处仅展示已完成收尾尝试的费用；本次及历史重试的已有用量仍计入实验总费用';
    const funds = el('p', 'ev-world-money');
    const fundsDetail = trial.world_money_detail;
    funds.dataset.status = !fundsDetail ? 'missing' : fundsDetail.complete ? 'complete' : 'incomplete';
    funds.append(el('span', 'ev-clock-kind', tr('用户开销', 'In-World')), el('span', 'ev-world-money-value', worldMoneyText(fundsDetail)));
    funds.title = `模拟资金支出（世界内，交接后）\n${worldMoneyDetail(fundsDetail)}`;
    const realSection = el('section', 'ev-clock-section ev-real-section');
    realSection.setAttribute('aria-label', '现实');
    realSection.append(el('h3', 'ev-clock-heading', tr('现实', 'Real Time')), progressLabel, progress, spend);
    const worldSection = el('section', 'ev-clock-section ev-world-section');
    worldSection.setAttribute('aria-label', '世界');
    worldSection.append(el('h3', 'ev-clock-heading', tr('世界', 'World Time')), world, worldProgress, funds);
    detail.append(realSection, worldSection, statusNode, outcome);
    const origin = el('span', 'ev-experiment-origin', tr(`实验 · ${trial.experiment_name}`, `Exp · ${trial.experiment_name}`));
    origin.title = `所属实验组：${trial.experiment_name}`;
    card.append(detail, origin);
    if (expanded) {
      for (const [label, value] of [['世界开场', trial.world_started_at], ['世界截止', trial.world_deadline_at]]) {
        if (typeof value === 'string' && value) card.append(el('p', 'ev-detail-time', `${label}：${value.replace('T', ' ')}`));
      }
    }
    if (expanded && trial.warnings?.length) card.append(el('p', 'ev-detail-warnings', trial.warnings.join('；')));
    return card;
  }

  function detailPanel() {
    let panel = $('ev-trial-popover');
    if (!panel) {
      panel = el('aside', 'ev-trial-popover');
      panel.id = 'ev-trial-popover';
      panel.hidden = true;
      panel.setAttribute('role', 'dialog');
      panel.setAttribute('aria-label', '运行详情');
      document.body.append(panel);
      panel.addEventListener('pointerenter', () => clearTimeout(detailCloseTimer));
      panel.addEventListener('pointerleave', scheduleDetailClose);
      panel.addEventListener('click', event => {
        if (event.target.closest('[data-close-trial-details]')) closeDetails(true);
      });
      panel.addEventListener('change', event => {
        const select = event.target.closest('.ev-attempt-select');
        if (select) handleAttemptChange(select.dataset.cellKey, Number(select.value));
      });
    }
    return panel;
  }

  function actionMenuEl() {
    let menu = $('ev-action-menu');
    if (!menu) {
      menu = el('div', 'ev-action-menu');
      menu.id = 'ev-action-menu';
      menu.hidden = true;
      menu.setAttribute('role', 'menu');
      document.body.append(menu);
    }
    return menu;
  }

  function closeActionMenu() {
    const menu = $('ev-action-menu');
    if (actionMenuAnchor) actionMenuAnchor.setAttribute('aria-expanded', 'false');
    actionMenuAnchor = null;
    actionMenuCard = null;
    if (menu) { menu.hidden = true; menu.replaceChildren(); }
  }

  async function runBoardCellAction(action, trial, cellKey) {
    if (!trial || !trial.experiment_id || trial.cell_index == null) return;
    const exp = trial.experiment_id, idx = trial.cell_index, att = trial.attempt_index;
    const msg = action === 'cancel'
      ? tr(`确认结束实验「${exp}」中的运行单元 #${idx}？`, `Stop active cell #${idx} in "${exp}"?`)
      : action === 'retry'
        ? tr(`以新轮次重试实验「${exp}」中的运行单元 #${idx}？`, `Re-run cell #${idx} in "${exp}" as a new attempt?`)
        : tr(`基于冻结证据重评单元 #${idx}（第 ${att} 轮，不重跑 Agent）？`, `Re-judge cell #${idx} (attempt #${att}) on frozen evidence?`);
    if (!confirm(msg)) return;
    closeActionMenu();
    closeDetails();
    clearError();
    try {
      const payload = action === 'rejudge' ? {indices: [idx], attempt: att} : {indices: [idx]};
      if (action === 'retry' && cellKey) selectedBoardAttempts.delete(cellKey);
      await api(`/api/experiments/${encodeURIComponent(exp)}/${action}`, {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      $('ev-announcement').textContent = action === 'cancel'
        ? tr(`已发送结束指令（#${idx}）。`, `Stopped cell #${idx}.`)
        : action === 'retry'
          ? tr(`已将单元 #${idx} 重新加入队列。`, `Queued retry for cell #${idx}.`)
          : tr(`已启动单元 #${idx} 冻结证据重评。`, `Started re-judge for cell #${idx}.`);
      await refresh({force: true});
    } catch (error) {
      requestError(error);
    }
  }

  function openActionMenu(button, card) {
    const data = trialDetails.get(card);
    if (!data?.trial) return;
    if (actionMenuAnchor === button && !$('ev-action-menu')?.hidden) {
      closeActionMenu();
      return;
    }
    closeDetails();
    closeActionMenu();
    const view = activeTrialForCell(data.cellKey, data.trial);
    const menu = actionMenuEl();
    const head = el('div', 'ev-action-menu-head', `${data.harness.label} · #${view.attempt_index || 1}`);
    menu.append(head);
    const addBtn = (label, cls, handler) => {
      const btn = el('button', `ev-action-item${cls ? ' ' + cls : ''}`, label);
      btn.type = 'button';
      btn.setAttribute('role', 'menuitem');
      btn.addEventListener('click', handler);
      menu.append(btn);
    };
    let hasControl = false;
    if (view.can_cancel) {
      hasControl = true;
      addBtn(tr('结束', 'Stop'), 'ev-action-danger', () => runBoardCellAction('cancel', view, data.cellKey));
    }
    if (view.can_retry) {
      hasControl = true;
      addBtn(tr('重试', 'Retry'), '', () => runBoardCellAction('retry', view, data.cellKey));
    }
    if (view.can_rejudge) {
      hasControl = true;
      addBtn(tr('仅重评', 'Re-judge'), '', () => runBoardCellAction('rejudge', view, data.cellKey));
    }
    const url = trialURL(view.url);
    if (url) {
      if (hasControl) menu.append(el('div', 'ev-action-sep'));
      const link = el('a', 'ev-action-item', tr('打开轨迹', 'Open Trajectory'));
      link.href = url;
      link.target = '_blank';
      link.rel = 'noopener';
      link.setAttribute('role', 'menuitem');
      link.addEventListener('click', () => closeActionMenu());
      menu.append(link);
    }
    if (!hasControl && !url) {
      menu.append(el('div', 'ev-action-empty', tr('暂无可执行操作', 'No actions available')));
    }
    menu.hidden = false;
    actionMenuAnchor = button;
    actionMenuCard = card;
    button.setAttribute('aria-expanded', 'true');
    const rect = button.getBoundingClientRect();
    const box = menu.getBoundingClientRect();
    const gap = 4;
    let left = rect.right - box.width;
    if (left < 8) left = rect.left;
    left = Math.max(8, Math.min(left, innerWidth - box.width - 8));
    let top = rect.bottom + gap;
    if (top + box.height > innerHeight - 8) top = Math.max(8, rect.top - box.height - gap);
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
  }

  function handleAttemptChange(cellKey, chosen) {
    if (!cellKey || !Number.isInteger(chosen)) return;
    const cached = trialCards.get(cellKey);
    if (!cached) return;
    const data = trialDetails.get(cached.node);
    if (!data?.trial) return;
    const attempts = Array.isArray(data.trial.attempts) ? data.trial.attempts : [];
    const latestIdx = attempts.length ? attempts[attempts.length - 1].attempt_index : data.trial.attempt_index;
    if (chosen === latestIdx) selectedBoardAttempts.delete(cellKey);
    else selectedBoardAttempts.set(cellKey, chosen);
    const nextNode = makeTrial(data.harness, data.trial, false, cellKey);
    cached.node = syncNode(cached.node, nextNode);
    cached.signature = JSON.stringify([data.trial, selectedBoardAttempts.get(cellKey) ?? null]);
    trialDetails.set(cached.node, data);
    if (detailAnchor === cached.node) refreshDetails();
    if (actionMenuCard === cached.node) closeActionMenu();
  }

  function positionDetails() {
    const panel = $('ev-trial-popover');
    if (!detailAnchor?.isConnected || !panel || panel.hidden) return;
    const anchor = detailAnchor.getBoundingClientRect(), box = panel.getBoundingClientRect();
    const gap = 10;
    let left = anchor.right + gap;
    if (left + box.width > innerWidth - gap) left = anchor.left - box.width - gap;
    left = Math.max(gap, Math.min(left, innerWidth - box.width - gap));
    panel.style.left = `${left}px`;
    panel.style.top = `${Math.max(gap, Math.min(anchor.top, innerHeight - box.height - gap))}px`;
  }

  function refreshDetails() {
    if (!detailAnchor) return;
    const data = trialDetails.get(detailAnchor);
    if (!detailAnchor.isConnected || !detailAnchor.getClientRects().length || !data?.trial) { closeDetails(); return; }
    const panel = detailPanel(), content = document.createDocumentFragment();
    const heading = el('div', 'ev-detail-heading');
    const close = el('button', 'ev-detail-close', '×');
    close.type = 'button';
    close.dataset.closeTrialDetails = '';
    close.setAttribute('aria-label', '关闭运行详情');
    heading.append(el('strong', '', tr('运行详情', 'Trial Details')), close);
    content.append(heading, el('p', 'ev-detail-context', `${data.task.label} · ${data.model.label}`), makeTrial(data.harness, data.trial, true, data.cellKey || ''));
    syncChildren(panel, content);
    panel.hidden = false;
    positionDetails();
  }

  function showDetails(card, pinned = false) {
    if (!trialDetails.get(card)?.trial) return;
    clearTimeout(detailOpenTimer); clearTimeout(detailCloseTimer);
    if (detailAnchor !== card) {
      detailPinned = false;
    }
    detailAnchor = card;
    dismissedHoverPoint = null;
    detailPinned ||= pinned;
    refreshDetails();
  }

  function closeDetails(restoreFocus = false) {
    clearTimeout(detailOpenTimer); clearTimeout(detailCloseTimer);
    const anchor = detailAnchor, panel = $('ev-trial-popover');
    detailAnchor = null; detailPinned = false;
    if (restoreFocus) dismissedHoverPoint = {...detailPointer};
    if (panel) panel.hidden = true;
    if (restoreFocus && anchor?.isConnected) {
      restoringDetailFocus = true;
      anchor.querySelector('.ev-trial-link')?.focus({preventScroll: true});
      restoringDetailFocus = false;
    }
  }

  function scheduleDetailClose() {
    clearTimeout(detailOpenTimer); clearTimeout(detailCloseTimer);
    detailCloseTimer = setTimeout(() => {
      const panel = $('ev-trial-popover'), focused = document.activeElement;
      if (!detailPinned && !detailAnchor?.matches(':hover') && !panel?.matches(':hover')
          && !detailAnchor?.contains(focused) && !panel?.contains(focused)) closeDetails();
    }, 160);
  }

  function axisHeading(item, dimension) {
    const heading = el('div', 'ev-axis-heading');
    heading.append(el('span', 'ev-axis-title', item.label));
    const action = el('button', 'ev-axis-button', item.hidden ? tr('恢复', 'Show') : tr('隐藏', 'Hide'));
    action.type = 'button';
    action.dataset.evMutation = '';
    action.setAttribute('aria-label', `${item.hidden ? '恢复' : '隐藏'}${dimension === 'task' ? '任务' : '模型'} ${item.label}`);
    action.title = item.hidden ? '恢复展示与统计' : '从展示与统计中排除；保留原始数据';
    action.addEventListener('click', () => {
      const key = dimension === 'task' ? 'hidden_task_ids' : 'hidden_model_ids';
      const ids = new Set(state.snapshot.board[key]);
      if (item.hidden) ids.delete(item.id); else ids.add(item.id);
      updateBoard({[key]: [...ids]});
    });
    heading.append(action);
    return heading;
  }

  // ---- Client-side filters (shared by matrix, leaderboard and statistics) ----
  const cellExperiment = cell => cell.trial?.experiment_id;
  const filterActive = () => Boolean(state.filters.task) || FILTER_KEYS.some(key => state.filters[key].size);

  function cellMatches(cell, snapshot) {
    const f = state.filters;
    if (f.task) {
      const query = f.task.trim().toLocaleLowerCase();
      const task = snapshot.tasks.find(item => item.id === cell.task_id);
      const label = `${cell.task_id} ${task?.label || ''}`.toLocaleLowerCase();
      if (query && !label.includes(query)) return false;
    }
    if (f.author.size && !f.author.has(cell.task_author || '（未知）')) return false;
    if (f.model.size && !f.model.has(cell.model_id)) return false;
    if (f.harness.size && !f.harness.has(cell.harness_id)) return false;
    if (f.experiment.size && !f.experiment.has(cellExperiment(cell))) return false;
    return true;
  }

  // Same rules as the server leaderboard (evaluation.leaderboard): latest
  // scored cells only, complete token counters only, cost over completed
  // trials, simulated money over complete documents; never invented zeros.
  function meanOf(trials, field) {
    const values = trials.map(trial => trial[field]).filter(finite);
    return values.length ? values.reduce((a, b) => a + b, 0) / values.length : null;
  }

  function meanCost(costs) {
    const sums = new Map(), counts = new Map();
    let complete = 0, partial = 0, zero = 0;
    for (const cost of costs) {
      if (!cost || !cost.complete) { partial += 1; continue; }
      complete += 1;
      if (!cost.amounts?.length) zero += 1;
      for (const item of cost.amounts || []) {
        sums.set(item.currency, (sums.get(item.currency) || 0) + item.amount);
        counts.set(item.currency, (counts.get(item.currency) || 0) + 1);
      }
    }
    return {
      amounts: [...sums.keys()].sort().map(currency => ({currency, amount: sums.get(currency) / (counts.get(currency) + zero), trials: counts.get(currency) + zero})),
      complete_trials: complete, incomplete_trials: partial,
    };
  }

  function moneyDetail(trial) {
    const detail = trial.world_money_detail;
    if (detail && typeof detail === 'object' && typeof detail.complete === 'boolean' && Array.isArray(detail.amounts)) return detail;
    const money = trial.world_money;
    if (money && typeof money.currency === 'string' && finite(money.amount)) return {complete: true, amounts: [{currency: money.currency, net: money.amount}]};
    return null;
  }

  function meanMoney(trials) {
    const rows = trials.map(moneyDetail);
    const complete = rows.filter(row => row && row.complete);
    const currencies = [...new Set(complete.flatMap(row => row.amounts.map(item => item.currency)))].sort();
    return {
      amounts: currencies.map(currency => ({currency, amount: Math.round(complete.reduce((sum, row) => sum + (row.amounts.find(item => item.currency === currency)?.net || 0), 0) / complete.length * 100) / 100})),
      complete_trials: complete.length,
      incomplete_trials: rows.filter(row => row && !row.complete).length,
      missing_trials: rows.filter(row => !row).length,
    };
  }

  function clientLeaderboard(cells, hiddenTasks, hiddenModels) {
    const models = new Map();
    for (const cell of cells) {
      if (hiddenTasks.has(cell.task_id) || hiddenModels.has(cell.model_id)) continue;
      if (!models.has(cell.model_id)) models.set(cell.model_id, []);
      models.get(cell.model_id).push({...cell.trial, harness_id: cell.harness_id});
    }
    const rows = [];
    for (const [model, trials] of models) {
      const scored = trials.filter(trial => finite(trial.score));
      const tokens = scored.filter(trial => trial.tokens_complete === true && finite(trial.tokens)).map(trial => trial.tokens);
      const completed = trials.filter(trial => trial.state === 'completed');
      const byHarness = (items, project) => {
        const groups = new Map();
        for (const trial of items) {
          const key = String(trial.harness_id);
          if (!groups.has(key)) groups.set(key, []);
          groups.get(key).push(trial);
        }
        return Object.fromEntries([...groups.keys()].sort().map(key => [key, project(groups.get(key))]));
      };
      rows.push({
        model_id: model, label: model,
        mean_score: meanOf(scored, 'score'),
        mean_tokens: tokens.length ? tokens.reduce((a, b) => a + b, 0) / tokens.length : null,
        mean_world_elapsed_seconds: meanOf(scored, 'world_elapsed_seconds'),
        world_money: meanMoney(scored),
        world_money_by_harness: byHarness(scored, meanMoney),
        mean_cost: meanCost(completed.map(trial => trial.cost)),
        mean_cost_by_harness: byHarness(completed, items => meanCost(items.map(trial => trial.cost))),
      });
    }
    rows.sort((a, b) => (a.mean_score === null) - (b.mean_score === null) || (b.mean_score || 0) - (a.mean_score || 0) || String(a.model_id).localeCompare(String(b.model_id)));
    let rank = 0, previous = null;
    rows.forEach((row, index) => {
      if (row.mean_score === null) { row.rank = null; return; }
      if (row.mean_score !== previous) rank = index + 1;
      row.rank = rank;
      previous = row.mean_score;
    });
    return rows;
  }

  // The view snapshot: the server snapshot narrowed to the filtered cells.
  // Axes keep only entries that still have a cell, so the matrix shrinks.
  function filteredSnapshot(snapshot) {
    if (!filterActive()) return snapshot;
    const cells = snapshot.cells.filter(cell => cellMatches(cell, snapshot));
    const has = key => new Set(cells.map(cell => cell[key]));
    const tasks = has('task_id'), models = has('model_id'), harnesses = has('harness_id');
    const experiments = state.filters.experiment.size
      ? snapshot.experiments.filter(item => state.filters.experiment.has(item.id))
      : snapshot.experiments;
    return {
      ...snapshot, cells, experiments,
      tasks: snapshot.tasks.filter(item => tasks.has(item.id)),
      models: snapshot.models.filter(item => models.has(item.id)),
      harnesses: snapshot.harnesses.filter(item => harnesses.has(item.id)),
      leaderboard: clientLeaderboard(cells, new Set(snapshot.board.hidden_task_ids), new Set(snapshot.board.hidden_model_ids)),
    };
  }

  function writeFilters() {
    const query = new URLSearchParams(location.search);
    for (const key of ['task', ...FILTER_KEYS]) query.delete(key);
    if (state.filters.task) query.set('task', state.filters.task);
    for (const key of FILTER_KEYS) for (const value of [...state.filters[key]].sort()) query.append(key, value);
    const search = query.toString();
    history.replaceState(null, '', location.pathname + (search ? `?${search}` : '') + location.hash);
  }

  function filterOptions(snapshot) {
    const authors = [...new Set(snapshot.cells.map(cell => cell.task_author || '（未知）'))].sort();
    return {
      author: authors.map(id => ({id, label: id})),
      model: snapshot.models.map(item => ({id: item.id, label: item.label})),
      harness: snapshot.harnesses.map(item => ({id: item.id, label: item.label})),
      experiment: snapshot.experiments.map(item => ({id: item.id, label: item.name})),
    };
  }

  function renderFilters(snapshot) {
    const options = filterOptions(snapshot);
    for (const key of FILTER_KEYS) {
      const list = $(`ev-filter-${key}`);
      const signature = JSON.stringify([options[key], [...state.filters[key]].sort()]);
      if (list.dataset.signature !== signature) {
        list.dataset.signature = signature;
        const fragment = document.createDocumentFragment();
        for (const option of options[key]) {
          const label = el('label', 'ev-choice'), checkbox = el('input');
          checkbox.type = 'checkbox';
          checkbox.value = option.id;
          checkbox.checked = state.filters[key].has(option.id);
          checkbox.addEventListener('change', () => {
            if (checkbox.checked) state.filters[key].add(option.id); else state.filters[key].delete(option.id);
            applyFilters();
          });
          label.append(checkbox, el('span', 'ev-choice-name', option.label));
          label.title = option.label;
          fragment.append(label);
        }
        if (!options[key].length) fragment.append(el('p', 'ev-empty', tr('暂无可选项', 'No options')));
        list.replaceChildren(fragment);
      }
      const count = state.filters[key].size;
      document.querySelector(`[data-filter-count="${key}"]`).textContent = count ? tr(`已选 ${count}`, `${count} selected`) : tr('全部', 'All');
    }
    if ($('ev-filter-task') !== document.activeElement) $('ev-filter-task').value = state.filters.task;
    const view = state.view_snapshot;
    $('ev-filter-status').textContent = filterActive() && view ? tr(`筛选后 ${view.cells.length} / ${snapshot.cells.length} 个单元格`, `Showing ${view.cells.length} / ${snapshot.cells.length} cells`) : '';
    $('ev-filter-clear').disabled = !filterActive();
  }

  function applyFilters() {
    writeFilters();
    if (state.snapshot) render(state.snapshot);
  }

  // ---- CSV export of the current (filtered) matrix ----
  function csvField(value) {
    const text = value === null || value === undefined ? '' : String(value);
    return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
  }

  function matrixCsv(view) {
    const showHidden = $('ev-show-hidden').checked;
    const tasks = view.tasks.filter(item => showHidden || !item.hidden);
    const models = view.models.filter(item => showHidden || !item.hidden);
    const columns = models.flatMap(model => view.harnesses.map(harness => ({model, harness})));
    const cells = new Map(view.cells.map(cell => [JSON.stringify([cell.task_id, cell.model_id, cell.harness_id]), cell]));
    const lines = [['任务', ...columns.map(({model, harness}) => `${model.label}/${harness.id}`)]];
    let pending = 0;
    for (const task of tasks) {
      const row = [task.id];
      for (const {model, harness} of columns) {
        const cell = cells.get(JSON.stringify([task.id, model.id, harness.id]));
        if (!cell || !cell.archive_path) { row.push(''); continue; }
        // Not yet archived: the deterministic destination, marked so it is not
        // mistaken for an existing directory.
        if (cell.archived === false) pending += 1;
        row.push(cell.archived === false ? `${cell.archive_path}#pending` : cell.archive_path);
      }
      lines.push(row);
    }
    return {text: '﻿' + lines.map(row => row.map(csvField).join(',')).join('\r\n') + '\r\n', pending};
  }

  function exportCsv() {
    const view = state.view_snapshot;
    if (!view) return;
    const {text, pending} = matrixCsv(view);
    const blob = new Blob([text], {type: 'text/csv;charset=utf-8'});
    const link = el('a');
    const stamp = new Date().toISOString().replace(/[-:]/g, '').slice(0, 15);
    link.href = URL.createObjectURL(blob);
    link.download = `evaluation-matrix-${stamp}.csv`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    $('ev-announcement').textContent = pending
      ? `已导出 CSV；${pending} 个 Trial 尚未归档，路径为预计归档位置并以 #pending 标记。`
      : '已导出 CSV。';
  }

  function renderMatrix(snapshot) {
    const showHidden = $('ev-show-hidden').checked;
    const tasks = snapshot.tasks.filter(item => showHidden || !item.hidden);
    const models = snapshot.models.filter(item => showHidden || !item.hidden);
    const layout = JSON.stringify([
      tasks.map(item => [item.id, item.label, item.hidden]),
      models.map(item => [item.id, item.label, item.hidden]),
      snapshot.harnesses.map(item => [item.id, item.label]),
    ]);
    const cells = new Map(snapshot.cells.map(cell => [JSON.stringify([cell.task_id, cell.model_id, cell.harness_id]), cell]));
    if (layout === matrixLayout) {
      for (const task of tasks) for (const model of models) for (const harness of snapshot.harnesses) {
        const key = JSON.stringify([task.id, model.id, harness.id]);
        const trial = cells.get(key)?.trial;
        const signature = JSON.stringify([trial, selectedBoardAttempts.get(key) ?? null]);
        const cached = trialCards.get(key);
        if (cached.signature !== signature) {
          cached.node = syncNode(cached.node, makeTrial(harness, trial, false, key));
          cached.signature = signature;
        }
        trialDetails.set(cached.node, {task, model, harness, trial, cellKey: key});
      }
      return tasks.length > 0 && models.length > 0;
    }
    matrixLayout = layout;
    trialCards.clear();
    $('ev-matrix').style.setProperty('--ev-model-count', String(models.length));
    $('ev-matrix').dataset.models = String(models.length);
    $('ev-matrix').dataset.tasks = String(tasks.length);
    const head = el('tr');
    const corner = el('th', 'ev-task-head', tr('任务 / 模型', 'Task / Model'));
    corner.scope = 'col';
    head.append(corner);
    for (const model of models) {
      const th = el('th', model.hidden ? 'ev-excluded' : '');
      th.scope = 'col';
      th.dataset.modelId = model.id;
      th.append(axisHeading(model, 'model'));
      head.append(th);
    }
    const body = document.createDocumentFragment();
    for (const task of tasks) {
      const row = el('tr');
      row.dataset.taskId = task.id;
      const th = el('th', task.hidden ? 'ev-excluded' : '');
      th.scope = 'row';
      th.append(axisHeading(task, 'task'));
      row.append(th);
      for (const model of models) {
        const td = el('td', task.hidden || model.hidden ? 'ev-excluded' : '');
        td.dataset.modelId = model.id;
        const group = el('div', 'ev-cell-grid');
        for (const harness of snapshot.harnesses) {
          const key = JSON.stringify([task.id, model.id, harness.id]);
          const trial = cells.get(key)?.trial;
          const node = makeTrial(harness, trial, false, key);
          trialCards.set(key, {node, signature: JSON.stringify([trial, selectedBoardAttempts.get(key) ?? null])});
          trialDetails.set(node, {task, model, harness, trial, cellKey: key});
          group.append(node);
        }
        td.append(group);
        row.append(td);
      }
      body.append(row);
    }
    const scroll = $('ev-matrix-scroll'), top = scroll.scrollTop, left = scroll.scrollLeft;
    $('ev-matrix-head').replaceChildren(head);
    $('ev-matrix-body').replaceChildren(body);
    scroll.scrollTop = top;
    scroll.scrollLeft = left;
    fitMatrix();
    return tasks.length > 0 && models.length > 0;
  }

  function renderRanking(snapshot) {
    const fragment = document.createDocumentFragment();
    for (const model of snapshot.leaderboard) {
      const row = el('tr');
      row.dataset.modelId = model.model_id;
      const rankCell = el('td');
      rankCell.append(el('span', `ev-rank${model.rank === 1 ? ' ev-rank-first' : ''}`, finite(model.rank) ? String(model.rank) : '—'));
      row.append(rankCell, el('td', 'ev-model-name', model.label), el('td', 'ev-score', score(model.mean_score)));
      row.append(el('td', '', finite(model.mean_tokens) ? Math.round(model.mean_tokens).toLocaleString(LOC) : tr('未提供', 'N/A')));
      row.append(el('td', '', duration(model.mean_world_elapsed_seconds)));
      const fundsCell = el('td', 'ev-mean-world-money', model.world_money ? worldMoneySummaryText(model.world_money, 'mean') : money(model.mean_world_money));
      const fundsHarness = Object.entries(model.world_money_by_harness || {}).map(([harness, mean]) => `${harness}：${worldMoneySummaryText(mean, 'mean')}`);
      fundsCell.title = worldMoneySummaryDetail(model.world_money, '每个最新已评分 Trial 的平均模拟资金净支出（世界内）') + (fundsHarness.length ? `\n按 Harness：\n${fundsHarness.join('\n')}` : '');
      row.append(fundsCell);
      const costCell = el('td', 'ev-mean-cost', meanCostText(model.mean_cost));
      const harnessLines = Object.entries(model.mean_cost_by_harness || {}).map(([harness, mean]) => `${harness}：${meanCostText(mean)}`);
      costCell.title = `最新成功完成的 Trial 的平均模型花费，不累计历史重试，仅统计完整记录\n完整 ${model.mean_cost?.complete_trials ?? 0}，不完整 ${model.mean_cost?.incomplete_trials ?? 0}` + (harnessLines.length ? `\n${harnessLines.join('\n')}` : '') + '\n* 有不完整记录未计入';
      row.append(costCell);
      fragment.append(row);
    }
    if (!snapshot.leaderboard.length) {
      const row = el('tr'), cell = el('td', 'ev-empty', tr('当前显示范围内暂无可排行的模型。', 'No models to rank in the current display scope.'));
      cell.colSpan = 7;  // rank, model, score, tokens, world time, world money, model cost
      row.append(cell);
      fragment.append(row);
    }
    syncChildren($('ev-ranking-body'), fragment);
    $('ev-ranking-rule').textContent = tr('按模型平均得分排序（满分 100）。仅统计未隐藏任务与模型的最新已评分结果；缺失指标不计均值。', 'Ranked by average score (out of 100) over visible tasks and models; missing metrics are excluded.');
  }

  function renderExperiments(snapshot) {
    const layout = JSON.stringify([snapshot.experiments.map(item => [item.id, item.name]), snapshot.harnesses]);
    if (layout === experimentLayout) return;
    experimentLayout = layout;
    const fragment = document.createDocumentFragment();
    for (const experiment of snapshot.experiments) {
      const chip = el('span', 'ev-chip');
      const name = el('span', 'ev-chip-label', experiment.name);
      name.title = experiment.name;
      const remove = el('button', '', '×');
      remove.type = 'button';
      remove.dataset.evMutation = '';
      remove.setAttribute('aria-label', `从看板移除实验 ${experiment.name}`);
      remove.title = '仅从看板移除，保留原始实验数据';
      remove.addEventListener('click', () => updateBoard({experiment_ids: state.snapshot.board.experiment_ids.filter(id => id !== experiment.id)}));
      chip.append(name, remove);
      fragment.append(chip);
    }
    if (!snapshot.experiments.length) fragment.append(el('span', 'ev-updated', tr('尚未选择实验组', 'No experiments selected')));
    $('ev-loaded-experiments').replaceChildren(fragment);
    $('ev-experiments-summary').textContent = tr(`已载入 ${snapshot.experiments.length} 个实验组`, `${snapshot.experiments.length} experiment(s) loaded`);
    const legend = document.createDocumentFragment();
    for (const harness of snapshot.harnesses) {
      const item = el('span', 'ev-legend-item');
      applyHarness(item, harness.id);
      item.append(el('i', 'ev-swatch'), document.createTextNode(harness.label));
      legend.append(item);
    }
    $('ev-legend').replaceChildren(legend);
  }

  function tokenText(tokens) {
    if (!tokens || typeof tokens !== 'object') return tr('未提供', 'N/A');
    if (finite(tokens.total)) return tokens.total.toLocaleString('zh-CN');
    return finite(tokens.known_total) ? `已记 ${tokens.known_total.toLocaleString('zh-CN')}（不完整）` : '未提供';
  }

  function phaseTime(seconds) {
    if (!finite(seconds) || seconds < 0) return tr('未提供', 'N/A');
    if (seconds > 0 && seconds < .001) return '<1毫秒';
    return seconds < 60 ? `${seconds.toLocaleString('zh-CN', {maximumFractionDigits: 3})}秒` : duration(seconds);
  }

  function outcomeCounts(cohort) {
    const outcomes = cohort.business_outcomes;
    if (!outcomes) return tr('未提供', 'N/A');
    return `${outcomes.completed} / ${outcomes.unfinished} / ${outcomes.unknown}`;
  }

  function statisticsTable(headers) {
    const scroll = el('div', 'ev-table-scroll');
    const table = el('table', 'ev-accounting-table');
    const head = el('thead'), row = el('tr'), body = el('tbody');
    for (const label of headers) {
      const cell = el('th', '', label);
      cell.scope = 'col';
      row.append(cell);
    }
    head.append(row);
    table.append(head, body);
    scroll.append(table);
    return {scroll, body};
  }

  function renderStatistics(snapshot) {
    const openPhases = new Set([...$('ev-accounting').querySelectorAll('.ev-phase-details[open]')].map(node => node.dataset.scope));
    const selected = state.filters.experiment.size
      ? snapshot.experiments.filter(item => state.filters.experiment.has(item.id))
      : snapshot.experiments;
    const entries = [
      ...(state.filters.experiment.size ? [] : [{name: tr('已载入实验合计', 'All Loaded Experiments'), statistics: snapshot.summary.statistics}]),
      ...selected,
    ].filter(item => item.statistics && typeof item.statistics === 'object');
    if (!entries.length) {
      syncChildren($('ev-accounting'), el('p', 'ev-empty', tr('当前范围暂无运行统计。', 'No run statistics in current scope.')));
      return;
    }
    const content = document.createDocumentFragment();
    const phaseNames = {
      queue: '排队', initializing: '初始化', environment_setup: '环境准备', agent_setup: 'Agent 准备',
      before_agent: '运行前准备', agent_execution: 'Agent 执行', terminal_observed: '终态结算',
      post_agent_environment: '运行后环境检查', agent_artifacts: '轨迹采集', verification: '评分',
      artifact_collection: '制品采集', before_cleanup_hook: '清理前收尾', environment_cleanup: '环境清理',
      model_evidence: '模型证据导出', result_persistence: '结果保存', end_hook: '结束收尾',
    };
    const executionNames = {...statusLabels, completed: '已结算', failed: '报错', closed: '已关闭', expired: '已过期'};
    for (const entry of entries) {
      const statistics = entry.statistics;
      const section = el('section', 'ev-accounting-group');
      section.append(el('h2', '', entry.name));
      section.append(el('p', 'ev-accounting-note', `${statistics.logical_combinations} 个逻辑运行 · ${statistics.distinct_task_builds} 个任务构建版本 · ${statistics.attempts} 次尝试 · ${statistics.retry_attempts} 次重试 · ${statistics.retried_combinations} 个组合发生重试`));
      if (statistics.missing_first_attempts) section.append(el('p', 'ev-accounting-note', `${statistics.missing_first_attempts} 个组合缺少首轮记录，首轮统计未补零。`));
      if (statistics.unassigned_attempts) section.append(el('p', 'ev-accounting-note', `${statistics.unassigned_attempts} 次尝试缺少组合标识，仅计入全部尝试。`));
      const table = statisticsTable(IS_ZH ? ['范围', '尝试数', '业务结果：完成 / 未完成 / 未记录', '运行状态', 'Token', '模型费用'] : ['Cohort', 'Attempts', 'Outcome: Done / Unfinished / Unknown', 'States', 'Tokens', 'API Cost']);
      for (const [key, label] of (IS_ZH ? [['first', '首轮'], ['latest', '最新尝试'], ['retries', '重试尝试'], ['all', '全部尝试']] : [['first', 'First'], ['latest', 'Latest'], ['retries', 'Retries'], ['all', 'All']])) {
        const cohort = statistics.cohorts?.[key];
        if (!cohort) continue;
        const row = el('tr');
        row.dataset.cohort = key;
        const states = Object.entries(cohort.states || {}).map(([name, count]) => `${executionNames[name] || name} ${count}`).join(' · ') || '无尝试';
        const tokens = el('td', '', tokenText(cohort.tokens));
        if (cohort.tokens) tokens.title = `完整 ${cohort.tokens.complete_attempts}，不完整 ${cohort.tokens.incomplete_attempts}，缺失 ${cohort.tokens.missing_attempts}；已记录量不等于最终总量`;
        const cost = el('td', '', costText(cohort.model_cost));
        cost.title = costDetail(cohort.model_cost);
        const ending = el('td', '', states);
        ending.title = Object.entries(cohort.termination_codes || {}).map(([name, count]) => `${name}：${count}`).join('\n');
        row.append(el('td', '', label), el('td', '', cohort.attempts), el('td', '', outcomeCounts(cohort)), ending, tokens, cost);
        table.body.append(row);
      }
      section.append(table.scroll);
      const phases = statistics.cohorts?.all?.phases || [];
      if (phases.length) {
        const details = el('details', 'ev-phase-details');
        details.dataset.scope = entry.id || 'selected-experiments';
        details.open = openPhases.has(details.dataset.scope);
        details.append(el('summary', '', tr('阶段耗时 P95（全部尝试）', 'Phase Duration P95 (All Attempts)')));
        const phaseTable = statisticsTable(IS_ZH ? ['阶段', 'P95', '完整样本', '缺少完整记录'] : ['Phase', 'P95', 'Complete', 'Missing']);
        for (const phase of phases) {
          const row = el('tr');
          row.append(el('td', '', phaseNames[phase.phase] || phase.phase), el('td', '', phaseTime(phase.p95_seconds)), el('td', '', phase.samples), el('td', '', phase.missing_attempts));
          phaseTable.body.append(row);
        }
        details.append(el('p', 'ev-accounting-note', '按已结束阶段的现实耗时计算；未结束或缺失记录不按 0 计算。P95 表示约 95% 的完整样本不超过此耗时。'), phaseTable.scroll);
        section.append(details);
      }
      content.append(section);
    }
    syncChildren($('ev-accounting'), content);
  }

  function setView(view, updateHash = true) {
    if (view !== 'matrix') { closeDetails(); closeActionMenu(); }
    state.view = view;
    if (updateHash) history.replaceState(null, '', location.pathname + location.search + `#${view}`);
    for (const name of VIEWS) {
      const active = view === name;
      $(`ev-tab-${name}`).setAttribute('aria-selected', String(active));
      $(`ev-tab-${name}`).tabIndex = active ? 0 : -1;
      // Statistics cover every attempt of the loaded groups, so they stay
      // available even when the filtered matrix has nothing to show.
      $(`ev-${name}-panel`).hidden = !active || !state.snapshot || (name !== 'accounting' && !$('ev-empty').hidden);
    }
    $('ev-empty').classList.toggle('ev-off-view', view === 'accounting');
  }

  function render(snapshot) {
    state.snapshot = snapshot;
    $('ev-experiment-count').textContent = String(snapshot.summary.selected_experiments);
    $('ev-task-count').textContent = String(snapshot.summary.visible_tasks);
    $('ev-model-count').textContent = String(snapshot.summary.visible_models);
    $('ev-harness-count').textContent = String(snapshot.summary.visible_harnesses);
    $('ev-running-count').textContent = String(snapshot.summary.running_count);
    $('ev-ended-count').textContent = String(snapshot.summary.ended_count);
    $('ev-ended-count').title = '纳入范围内最新尝试已结束的 Trial，包含完成、失败和已停止；不重复计算历史重试';
    const timestamp = new Date(snapshot.updated_at);
    $('ev-updated').textContent = Number.isNaN(timestamp.getTime()) ? tr('数据已更新', 'Updated') : tr('更新于 ', 'Updated ') + timestamp.toLocaleTimeString(LOC, {hour: '2-digit', minute: '2-digit', second: '2-digit'});
    $('ev-updated').title = Number.isNaN(timestamp.getTime()) ? '' : timestamp.toLocaleString('zh-CN');
    const view = filteredSnapshot(snapshot);
    state.view_snapshot = view;
    renderExperiments(snapshot);
    renderFilters(snapshot);
    renderStatistics(snapshot);
    const matrixVisible = renderMatrix(view);
    renderRanking(view);
    $('ev-loading').hidden = true;
    $('ev-empty').hidden = matrixVisible;
    const noExperiments = !snapshot.board.experiment_ids.length;
    const filtered = !noExperiments && filterActive() && !view.cells.length;
    $('ev-empty-title').textContent = noExperiments ? tr('从一个实验组开始', 'Start with an experiment group') : filtered ? tr('没有符合筛选条件的单元格', 'No matching cells') : tr('当前范围没有可显示的单元格', 'No visible cells in scope');
    $('ev-empty-description').textContent = noExperiments ? tr('勾选要展示的实验组，任务、模型与 harness 会自动对齐。', 'Select experiment groups to display; tasks, models, and harnesses align automatically.') : filtered ? tr('调整或清除筛选条件后再试。', 'Adjust or clear your filters and try again.') : tr('可恢复已隐藏的任务或模型，或调整实验组选择。', 'Restore hidden tasks/models or adjust experiment selection.');
    $('ev-empty-action').textContent = noExperiments ? tr('管理实验组', 'Manage Experiments') : filtered ? tr('清除筛选', 'Clear Filters') : snapshot.tasks.length ? tr('恢复显示范围', 'Manage Display Scope') : tr('管理实验组', 'Manage Experiments');
    $('ev-empty-action').dataset.action = noExperiments || !snapshot.tasks.length ? 'import' : filtered ? 'clear-filters' : 'manage';
    $('ev-export').disabled = !view.cells.length;
    setView(state.view, false);
    fitMatrix();
    // Bound session memory while retaining observations for hidden axes.
    while (observedTimes.size > 10000) observedTimes.delete(observedTimes.keys().next().value);
    if (snapshot.warnings?.length) $('ev-matrix-note').textContent = tr('现实与世界时间分别显示进度；+ 表示最近一次记录。', 'Real and world time progress are shown separately; + indicates last recorded value. ') + snapshot.warnings.join('; ');
    else $('ev-matrix-note').textContent = tr('每个运行分别显示现实与世界时间进度；世界总预算 = DDL − 开场时间。无 DDL 时显示“无截止时间”。+ 表示最近已记录的时长，当前可能更长。更多任务随页面向下展开。', 'Real and world time progress are shown separately per run; world budget = DDL - world start. + indicates last recorded elapsed time.');
    setControls();
    refreshDetails();
  }

  function resetExperimentDraft() {
    state.experimentBaseline = new Set(state.snapshot.board.experiment_ids);
    state.selectedExperiments = new Set(state.experimentBaseline);
    state.experimentDraftRevision = state.snapshot.board.revision;
  }

  function updateImportSelection() {
    const added = [...state.selectedExperiments].filter(id => !state.experimentBaseline.has(id)).length;
    const removed = [...state.experimentBaseline].filter(id => !state.selectedExperiments.has(id)).length;
    $('ev-import-selection').textContent = tr(`已选 ${state.selectedExperiments.size} 组 · 新增 ${added} · 移除 ${removed}`, `${state.selectedExperiments.size} selected · +${added} · -${removed}`);
    $('ev-import-submit').disabled = (!added && !removed) || state.mutating || state.catalogLoading;
    $('ev-import-select-all').disabled = state.mutating || state.catalogLoading;
    $('ev-import-clear').disabled = state.mutating || state.catalogLoading;
  }

  function renderCatalog() {
    const loaded = new Set(state.snapshot?.board.experiment_ids || []);
    const query = $('ev-experiment-search').value.trim().toLocaleLowerCase();
    const visible = state.catalog.filter(item => item.name.toLocaleLowerCase().includes(query));
    const fragment = document.createDocumentFragment();
    for (const experiment of visible) {
      const label = el('label', 'ev-choice');
      const checkbox = el('input');
      checkbox.type = 'checkbox';
      checkbox.value = experiment.id;
      checkbox.disabled = state.mutating;
      checkbox.checked = state.selectedExperiments.has(experiment.id);
      checkbox.addEventListener('change', () => {
        if (checkbox.checked) state.selectedExperiments.add(experiment.id); else state.selectedExperiments.delete(experiment.id);
        updateImportSelection();
      });
      const copy = el('span', 'ev-choice-copy');
      copy.append(el('span', 'ev-choice-name', experiment.name));
      const date = new Date(experiment.created_at || '');
      const parts = [Number.isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN')].filter(Boolean);
      copy.append(el('span', 'ev-choice-detail', parts.join(' · ')));
      label.append(checkbox, copy);
      if (loaded.has(experiment.id)) label.append(el('span', 'ev-choice-badge', tr('当前展示', 'Loaded')));
      fragment.append(label);
    }
    if (!visible.length) fragment.append(el('p', 'ev-empty', state.catalog.length ? tr('没有匹配的实验组。', 'No matching experiments.') : tr('暂无可管理的实验组。', 'No experiments available.')));
    $('ev-experiment-list').replaceChildren(fragment);
    updateImportSelection();
  }

  async function openImport() {
    if (!state.snapshot || state.mutating) return;
    resetExperimentDraft();
    state.catalogLoading = true;
    state.catalog = [];
    $('ev-experiment-search').value = '';
    clearError('ev-import-error');
    $('ev-experiment-list').replaceChildren(el('p', 'ev-empty', tr('正在读取实验组…', 'Loading experiments…')));
    updateImportSelection();
    $('ev-import-dialog').showModal();
    try {
      const data = await api('/api/evaluation/experiments');
      const catalog = new Map(data.experiments.map(item => [item.id, item]));
      for (const item of state.snapshot.experiments) if (!catalog.has(item.id)) catalog.set(item.id, item);
      for (const id of state.experimentBaseline) if (!catalog.has(id)) catalog.set(id, {id, name: id});
      state.catalog = [...catalog.values()].sort((a, b) => Number(state.experimentBaseline.has(b.id)) - Number(state.experimentBaseline.has(a.id)));
      state.catalogLoading = false;
      renderCatalog();
    } catch (error) { state.catalogLoading = false; requestError(error, 'ev-import-error'); $('ev-experiment-list').replaceChildren(); updateImportSelection(); }
  }

  function renderManage() {
    for (const [dimension, items] of [['tasks', state.snapshot.tasks], ['models', state.snapshot.models]]) {
      const fragment = document.createDocumentFragment();
      for (const item of items) {
        const label = el('label', 'ev-choice'), checkbox = el('input');
        checkbox.type = 'checkbox';
        checkbox.value = item.id;
        checkbox.checked = !item.hidden;
        label.append(checkbox, el('span', 'ev-choice-name', item.label));
        fragment.append(label);
      }
      if (!items.length) fragment.append(el('p', 'ev-empty', tr('暂无项目', 'No items')));
      $(`ev-manage-${dimension}`).replaceChildren(fragment);
    }
  }

  function openManage() {
    if (!state.snapshot || state.mutating) return;
    clearError('ev-manage-error');
    renderManage();
    $('ev-manage-dialog').showModal();
  }

  $('ev-refresh').addEventListener('click', () => refresh({force: true}));
  $('ev-matrix-body').addEventListener('pointerover', event => {
    if (actionMenuAnchor) return;
    if (event.target.closest('.ev-gear-btn,.ev-attempt-select')) return;
    const card = event.target.closest('.ev-trial');
    if (event.pointerType === 'touch' || !card || !trialDetails.get(card)?.trial || dismissedHoverPoint || card.contains(event.relatedTarget) || detailPinned) return;
    clearTimeout(detailOpenTimer); clearTimeout(detailCloseTimer);
    detailOpenTimer = setTimeout(() => { if (!actionMenuAnchor) showDetails(card); }, 120);
  });
  $('ev-matrix-body').addEventListener('pointerout', event => {
    const card = event.target.closest('.ev-trial');
    if (card && !card.contains(event.relatedTarget)) {
      scheduleDetailClose();
    }
  });
  document.addEventListener('pointermove', event => {
    detailPointer = {x: event.clientX, y: event.clientY};
    // Hiding a panel can reveal a different card under a stationary cursor.
    // An explicit dismissal lasts until real pointer movement or activation.
    if (dismissedHoverPoint && Math.hypot(detailPointer.x - dismissedHoverPoint.x, detailPointer.y - dismissedHoverPoint.y) > 3) {
      dismissedHoverPoint = null;
      const card = event.target.closest('#ev-matrix-body .ev-trial');
      if (card && event.pointerType !== 'touch' && !detailPinned && !actionMenuAnchor && !event.target.closest('.ev-gear-btn,.ev-attempt-select')) {
        clearTimeout(detailOpenTimer);
        detailOpenTimer = setTimeout(() => { if (!actionMenuAnchor) showDetails(card); }, 120);
      }
    }
  });
  $('ev-matrix-body').addEventListener('change', event => {
    const select = event.target.closest('.ev-attempt-select');
    if (!select) return;
    event.stopPropagation();
    handleAttemptChange(select.dataset.cellKey, Number(select.value));
  });
  $('ev-matrix-body').addEventListener('click', event => {
    const gear = event.target.closest('.ev-gear-btn');
    if (gear) {
      event.preventDefault();
      event.stopPropagation();
      const card = gear.closest('.ev-trial');
      if (card) openActionMenu(gear, card);
      return;
    }
    if (event.target.closest('.ev-attempt-select')) {
      event.stopPropagation();
    }
  });
  document.addEventListener('focusin', event => {
    if (restoringDetailFocus || actionMenuAnchor) return;
    if (event.target.closest('.ev-gear-btn,.ev-attempt-select,#ev-action-menu')) return;
    const card = event.target.closest('#ev-matrix-body .ev-trial');
    if (card) showDetails(card);
    else if (!$('ev-trial-popover')?.contains(event.target)) closeDetails();
  });
  document.addEventListener('pointerdown', event => {
    if (actionMenuAnchor && !actionMenuAnchor.contains(event.target) && !$('ev-action-menu')?.contains(event.target)) {
      closeActionMenu();
    }
    if (detailAnchor && !detailAnchor.contains(event.target) && !$('ev-trial-popover')?.contains(event.target)) closeDetails();
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      if (actionMenuAnchor) { event.preventDefault(); closeActionMenu(); return; }
      if (detailAnchor) { event.preventDefault(); closeDetails(true); }
    }
  });
  window.addEventListener('scroll', event => {
    if (!$('ev-action-menu')?.contains(event.target)) closeActionMenu();
    if (!$('ev-trial-popover')?.contains(event.target)) closeDetails();
  }, true);
  window.addEventListener('resize', () => { positionDetails(); closeActionMenu(); });
  $('ev-import').addEventListener('click', openImport);
  $('ev-manage').addEventListener('click', openManage);
  function clearFilters() {
    state.filters = {task: '', ...Object.fromEntries(FILTER_KEYS.map(key => [key, new Set()]))};
    applyFilters();
  }
  $('ev-empty-action').addEventListener('click', () => {
    const action = $('ev-empty-action').dataset.action;
    if (action === 'manage') openManage(); else if (action === 'clear-filters') clearFilters(); else openImport();
  });
  $('ev-filter-clear').addEventListener('click', clearFilters);
  let taskFilterTimer;
  $('ev-filter-task').addEventListener('input', () => {
    clearTimeout(taskFilterTimer);
    taskFilterTimer = setTimeout(() => { state.filters.task = $('ev-filter-task').value.trim(); applyFilters(); }, 200);
  });
  $('ev-export').addEventListener('click', exportCsv);
  for (const fold of document.querySelectorAll('.ev-multi')) {
    fold.addEventListener('toggle', () => {
      if (fold.open) for (const other of document.querySelectorAll('.ev-multi[open]')) if (other !== fold) other.open = false;
    });
  }
  document.addEventListener('pointerdown', event => {
    for (const fold of document.querySelectorAll('.ev-multi[open]')) if (!fold.contains(event.target)) fold.open = false;
  });
  try {
    const remembered = localStorage.getItem(FOLD_KEY);
    if (remembered !== null) $('ev-experiments-fold').open = remembered === '1';
  } catch (_) { /* storage disabled: default open */ }
  $('ev-experiments-fold').addEventListener('toggle', () => {
    try { localStorage.setItem(FOLD_KEY, $('ev-experiments-fold').open ? '1' : '0'); } catch (_) { /* ignore */ }
  });
  $('ev-show-hidden').addEventListener('change', () => { if (state.snapshot) render(state.snapshot); });
  $('ev-experiment-search').addEventListener('input', renderCatalog);
  for (const [id, selected] of [['ev-import-select-all', true], ['ev-import-clear', false]]) {
    $(id).addEventListener('click', () => {
      const query = $('ev-experiment-search').value.trim().toLocaleLowerCase();
      for (const item of state.catalog.filter(item => item.name.toLocaleLowerCase().includes(query))) {
        if (selected) state.selectedExperiments.add(item.id); else state.selectedExperiments.delete(item.id);
      }
      renderCatalog();
    });
  }
  $('ev-auto').addEventListener('change', () => { if ($('ev-auto').checked) refresh({force: true}); });
  $('ev-import-submit').addEventListener('click', async () => {
    const ids = [...state.selectedExperiments];
    if (await updateBoard({experiment_ids: ids, revision: state.experimentDraftRevision}, 'ev-import-error')) $('ev-import-dialog').close();
  });
  $('ev-manage-submit').addEventListener('click', async () => {
    const hidden = dimension => [...$(`ev-manage-${dimension}`).querySelectorAll('input[type=checkbox]')].filter(input => !input.checked).map(input => input.value);
    if (await updateBoard({hidden_task_ids: hidden('tasks'), hidden_model_ids: hidden('models')}, 'ev-manage-error')) $('ev-manage-dialog').close();
  });
  for (const dimension of ['tasks', 'models']) $('ev-restore-' + dimension).addEventListener('click', () => {
    for (const checkbox of $(`ev-manage-${dimension}`).querySelectorAll('input[type=checkbox]')) checkbox.checked = true;
  });
  for (const button of document.querySelectorAll('[data-close-dialog]')) button.addEventListener('click', () => $(button.dataset.closeDialog).close());
  for (const view of VIEWS) {
    const tab = $(`ev-tab-${view}`);
    tab.addEventListener('click', () => setView(view));
    tab.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const index = VIEWS.indexOf(view);
      const next = event.key === 'Home' ? VIEWS[0] : event.key === 'End' ? VIEWS[VIEWS.length - 1]
        : VIEWS[(index + (event.key === 'ArrowRight' ? 1 : VIEWS.length - 1)) % VIEWS.length];
      setView(next);
      $(`ev-tab-${next}`).focus();
    });
  }
  window.addEventListener('hashchange', () => setView(viewFromHash(), false));
  window.addEventListener('popstate', () => { state.filters = readFilters(); if (state.snapshot) render(state.snapshot); });
  new ResizeObserver(fitMatrix).observe($('ev-matrix-scroll'));
  window.addEventListener('resize', fitMatrix);
  document.addEventListener('visibilitychange', () => { if (!document.hidden && $('ev-auto').checked) refresh({force: true}); });
  setInterval(() => { if (!document.hidden && $('ev-auto').checked && !$('ev-import-dialog').open && !$('ev-manage-dialog').open) refresh(); }, 10000);
  setView(state.view, false);
  refresh();
})();
