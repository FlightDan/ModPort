'use strict';
const $ = (id) => document.getElementById(id);
const labels = {
  running: '进行中',
  interrupted: '执行中断／待恢复',
  active: '进行中',
  leased: '执行中',
  submitted: '已派发',
  starting: '启动中',
  succeeded: '执行完成',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
  waiting: '等待处理',
  blocked: '步骤受阻',
  planned: '等待依赖',
  pending: '尚未开始',
  queued: '排队中',
  ready: '已就绪',
  retrying: '等待重试',
  timed_out: '已超时',
  dead: '已停止',
  unknown: '状态未知',
  unavailable: '无法读取',
  skipped: '已跳过',
  pending_dispatch: '等待派发',
  recovery_required: '等待恢复',
  superseded: '历史记录',
  stopped: '已停止',
  invalidated: '等待返工',
  error: '错误',
  done: '完成',
  stop: '停止',
};
const symbols = {
  running: '◉',
  active: '◉',
  leased: '◉',
  submitted: '◉',
  starting: '◉',
  succeeded: '✓',
  completed: '✓',
  failed: '!',
  error: '!',
  waiting: 'Ⅱ',
  blocked: 'Ⅱ',
  cancelled: '−',
  stopped: '−',
  superseded: '−',
  pending: '○',
  queued: '○',
};
let selectedRun = '',
  selectedStep = '',
  taskDetail = null,
  evidenceDetail = null,
  liveDetail = null,
  taskQueryValue = '',
  viewMode = 'topo',
  listFilter = 'auto',
  autoRefresh = true,
  epoch = 0,
  timer,
  busy = false,
  loggedIn = false;
const openAttempts = new Map();
const openGroups = new Map();
const unblockDrafts = new Map();
let revealStep = false;

function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined && text !== null) n.textContent = String(text);
  if (cls) n.className = cls;
  return n;
}
function badge(state) {
  return el(
    'span',
    `${symbols[state] || '·'} ${labels[state] || state || '状态未知'}`,
    `badge ${Object.hasOwn(labels, state) ? state : 'unknown'}`,
  );
}
function acceptanceLabel(status) {
  const names = { unverified: '未验证', verified: '已验证', failed: '未通过' };
  return Object.hasOwn(names, status) ? names[status] : '状态未知';
}
function date(value) {
  if (!value) return '暂无记录';
  const d = new Date(typeof value === 'number' ? value * 1000 : value);
  return Number.isNaN(d.valueOf()) ? String(value) : d.toLocaleString('zh-CN', { hour12: false });
}
function formatDuration(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return '未知';
  const s = Math.floor(seconds);
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (d > 0) return `${d}天 ${h}小时 ${m}分`;
  if (h > 0) return `${h}小时 ${m}分`;
  if (m > 0) return `${m}分 ${rem}秒`;
  return `${rem}秒`;
}
function formatAgo(epochSec) {
  if (typeof epochSec !== 'number' || !Number.isFinite(epochSec)) return '未知';
  const delta = Math.max(0, Math.round(Date.now() / 1000 - epochSec));
  if (delta < 5) return '刚刚';
  if (delta < 60) return `${delta} 秒前`;
  return `${formatDuration(delta)}前`;
}
function formatTokens(n) {
  if (typeof n !== 'number' || !Number.isFinite(n)) return '未知';
  return Math.round(n).toLocaleString('zh-CN');
}
function formatPct(ratio) {
  if (typeof ratio !== 'number' || !Number.isFinite(ratio)) return '-';
  return `${(ratio * 100).toFixed(1)}%`;
}
function formatTokenSummary(tu) {
  if (!tu || typeof tu !== 'object') return null;
  const used = tu.used_tokens;
  const bd = tu.token_breakdown;
  if (typeof used !== 'number' || !Number.isFinite(used)) return null;
  const cap = typeof tu.max_tokens === 'number' && Number.isFinite(tu.max_tokens)
    ? ` / ${formatTokens(tu.max_tokens)}`
    : '';
  if (bd && typeof bd.total_input_tokens === 'number') {
    const partial = bd.breakdown_complete ? '' : ' · 仅部分轮次含细分';
    const hitPct = bd.total_input_tokens > 0 ? ` (${formatPct(bd.cache_hit_ratio)})` : '';
    const reasPct = bd.output_tokens > 0 ? ` / ${formatPct(bd.reasoning_ratio)}` : '';
    const writePart = bd.cache_creation_input_tokens > 0
      ? ` · 缓存写入 ${formatTokens(bd.cache_creation_input_tokens)}`
      : '';
    return `Token 消耗：总计 ${formatTokens(used)}${cap}（未命中输入 ${formatTokens(bd.input_tokens)} · 缓存命中 ${formatTokens(bd.cache_read_input_tokens)}${hitPct}${writePart} · 输出 ${formatTokens(bd.output_tokens)} [含推理 ${formatTokens(bd.reasoning_tokens)}${reasPct}]${partial}）`;
  }
  return `Token 消耗：总计 ${formatTokens(used)}${cap}（未拆分缓存／推理细分）`;
}
async function api(path, body) {
  const response = await fetch(path, {
    credentials: 'same-origin',
    cache: 'no-store',
    signal: AbortSignal.timeout(15000),
    ...(body === undefined
      ? {}
      : {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        }),
  });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || '读取失败');
    error.status = response.status;
    throw error;
  }
  return data;
}
function showLogin(message = '') {
  $('password').type = 'password';
  $('toggle-password').textContent = '显示';
  $('toggle-password').setAttribute('aria-label', '显示密码');
  $('toggle-password').setAttribute('aria-pressed', 'false');
  loggedIn = false;
  disposeWorkflow($('stages'));
  epoch++;
  clearTimeout(timer);
  $('workspace').hidden = true;
  $('login').hidden = false;
  $('logout').hidden = true;
  $('initial-loading').hidden = true;
  $('login-error').textContent = message;
  $('password').focus();
}
function showWorkspace() {
  loggedIn = true;
  $('login').hidden = true;
  $('workspace').hidden = false;
  $('logout').hidden = false;
  $('initial-loading').hidden = true;
}
function notice(message = '') {
  $('notice').textContent = message;
  $('notice').hidden = !message;
}
function driverSummary(health) {
  if (!health || typeof health !== 'object') return '未知';
  const map = {
    healthy: '正常存活',
    stopped: '已结束',
    interrupted: '中断待恢复',
    unresponsive: '心跳超时',
    uncertain: '跨命名空间观察中',
    unknown: '未知',
  };
  const base = map[health.status] || health.status || '未知';
  if (health.status === 'stopped') {
    return health.reason && health.reason !== 'sdk_run_terminal'
      ? `${base} · ${health.reason}`
      : base;
  }
  return typeof health.heartbeat_age_seconds === 'number' &&
    ['healthy', 'unresponsive', 'uncertain', 'interrupted'].includes(health.status)
    ? `${base} (${Math.round(health.heartbeat_age_seconds)}s)`
    : base;
}
function watchdogSummary(wd) {
  if (!wd || typeof wd !== 'object') return '未启用 / 未知';
  const ago = wd.observed_at ? ' · ' + formatAgo(wd.observed_at) : '';
  if (wd.suppressed) {
    return `已停用 (suppressed${wd.suppress_reason ? ' · ' + wd.suppress_reason : ''})${ago}`;
  }
  if (wd.state === 'stopped') {
    return `已停止 (stopped${wd.reason ? ' · ' + wd.reason : ''})${ago}`;
  }
  if (wd.state === 'terminal') {
    return `已结束 (terminal${wd.reason ? ' · ' + wd.reason : ''})${ago}`;
  }
  const modeText = wd.mode === 'standby' ? 'standby 只读待命' : wd.mode || '';
  return `${wd.state || '未知'}${modeText ? ' · ' + modeText : ''}${ago}`;
}
function makeProgressBar(counts) {
  const wrap = el('div', undefined, 'progress-wrap');
  const total = counts?.scheduled || counts?.total || 0;
  const done = counts?.succeeded || 0;
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
  const track = el('div', undefined, 'progress-track');
  const fill = el('div', undefined, 'progress-fill');
  fill.style.width = `${pct}%`;
  track.append(fill);
  const label = el(
    'div',
    `已完成 ${done} / ${counts?.total || total} 阶段 (${pct}%)` +
      (counts?.running ? ` · 进行中 ${counts.running}` : '') +
      (counts?.failed ? ` · 失败 ${counts.failed}` : ''),
    'meta',
  );
  wrap.append(track, label);
  return wrap;
}
function renderList(runs) {
  const list = $('run-list');
  list.replaceChildren();
  if (!runs.length) {
    list.append(el('p', '此目录还没有迁移运行。新任务出现后会自动显示。', 'empty'));
    return;
  }
  const liveRuns = runs.filter((r) => ['running', 'waiting'].includes(r.state));
  const interruptedRuns = runs.filter((r) => r.state === 'interrupted');
  const currentRuns = runs.filter((r) => ['running', 'waiting', 'interrupted'].includes(r.state));
  const historicalCount = runs.length - currentRuns.length;
  const useCurrent = listFilter === 'active' || (listFilter === 'auto' && currentRuns.length > 0);
  const shown = useCurrent && currentRuns.length ? currentRuns : runs;

  const toolbar = el('div', undefined, 'list-toolbar');
  const summaryParts = [`当前活跃 ${liveRuns.length} 个`];
  if (interruptedRuns.length) summaryParts.push(`异常中断待恢复 ${interruptedRuns.length} 个`);
  if (historicalCount > 0) summaryParts.push(`历史已停用／归档 ${historicalCount} 个`);
  const summary = el(
    'span',
    `${summaryParts.join(' · ')}（共发现 ${runs.length} 条记录，点击卡片进入实时进度大盘）`,
    'meta',
  );
  const btn = el(
    'button',
    useCurrent && currentRuns.length < runs.length
      ? `显示全部记录 (${runs.length})`
      : currentRuns.length
        ? `仅看当前实例 (${currentRuns.length})`
        : `全部记录 (${runs.length})`,
    'secondary-btn',
  );
  btn.type = 'button';
  btn.disabled = currentRuns.length === 0 || currentRuns.length === runs.length;
  btn.onclick = () => {
    listFilter = useCurrent ? 'all' : 'active';
    renderList(runs);
  };
  toolbar.append(summary, btn);
  list.append(toolbar);

  for (const run of shown) {
    const link = el('a', undefined, 'run-card' + (['running', 'waiting'].includes(run.state) ? ' is-live' : ''));
    link.href = `#run=${encodeURIComponent(run.id)}`;
    link.dataset.focus = `run:${run.id}`;
    const identity = el('div');
    identity.append(
      el('div', run.mod_id || run.run_id, 'run-name'),
      el('div', `${run.source_version || '未知版本'} → ${run.target_version || '未知版本'}`, 'meta'),
      el('div', run.run_id, 'meta'),
    );
    const current = el('div', undefined, 'run-current');
    current.append(
      el(
        'div',
        run.error ||
          ((run.active_steps || []).length
            ? `当前运行：${run.active_steps.join('、')}`
            : run.state === 'succeeded'
              ? '迁移已全部完成'
              : '点击查看详细进度'),
      ),
    );
    if (run.step_counts) current.append(makeProgressBar(run.step_counts));
    current.append(
      el(
        'div',
        `驱动：${driverSummary(run.runner_health)} · 看门狗：${watchdogSummary(run.watchdog_health)}`,
        'meta',
      ),
      el(
        'div',
        `业务验收：${acceptanceLabel(run.acceptance_status)} · 最近更新 ${date(run.updated_at)}`,
        'meta',
      ),
    );
    if (run.unblock_action?.can_unblock) {
      const rec = run.unblock_action.recommended_displays || [];
      current.append(
        el(
          'div',
          rec.length
            ? `可操作：推荐提交返工到 ${rec.join('、')}`
            : '可操作：支持一键阻塞修复并继续执行',
          'meta unblock-hint',
        ),
      );
    }
    link.append(identity, current, badge(run.state));
    list.append(link);
  }
}
function renderPanel(step, live) {
  const panel = $('step-panel');
  panel.replaceChildren();
  if (!step) {
    panel.append(el('p', '点击任一步骤查看摘要与实时日志动态。', 'muted'));
    return;
  }
  const title = el('div', undefined, 'detail-title');
  const heading = el('h2', step.label);
  heading.tabIndex = -1;
  title.append(heading, badge(step.state));
  panel.append(title);
  if (step.task_id) {
    panel.append(el('p', `任务 ID：${step.task_id} · 阶段：${step.stage_id || '-'}`, 'meta'));
  }
  for (const [label, value] of [
    ['这一步做什么', step.purpose],
    ['关键输入', step.inputs],
    ['当前进展', step.progress],
    ['结果', step.result || '暂无结果'],
    ['失败原因', step.error],
    ['摘要读取', step.summary_error],
  ]) {
    if (!value || (Array.isArray(value) && !value.length)) continue;
    panel.append(el('h3', label));
    if (Array.isArray(value)) {
      const ul = el('ul');
      value.forEach((v) => ul.append(el('li', v)));
      panel.append(ul);
    } else panel.append(el('p', value, label === '失败原因' ? 'error' : ''));
  }
  const matchedAgents = [
    ...(live?.active_agents || []),
    ...(live?.recent_agents || []),
  ].filter((a) => a.agent === step.stage_id || (step.task_id && a.request_id?.includes(`:${step.task_id}:`)));
  if (matchedAgents.length) {
    panel.append(el('h3', '关联 Agent 实时活动'));
    for (const ag of matchedAgents.slice(0, 2)) {
      panel.append(renderAgentCard(ag, true));
    }
  }
  if (step.attempts?.length) {
    panel.append(el('h3', '执行记录'));
    step.attempts.forEach((attempt, i) => {
      const d = el('details', undefined, 'attempt');
      const key = `${selectedRun}:${step.id}:${i}`;
      d.open = openAttempts.has(key) ? openAttempts.get(key) : i === step.attempts.length - 1;
      d.addEventListener('toggle', () => {
        if (d.isConnected) openAttempts.set(key, d.open);
      });
      const s = el('summary');
      s.dataset.focus = `attempt:${key}`;
      s.append(el('span', attempt.label || `第 ${i + 1} 次`), badge(attempt.state));
      d.append(s, el('p', attempt.detail || '暂无结果', 'muted'));
      if (attempt.execution_attempt)
        d.append(
          el(
            'p',
            `技术执行 ${attempt.execution_attempt} 次 · 重试 ${attempt.execution_retries || 0} 次`,
            'meta',
          ),
        );
      panel.append(d);
    });
  }
}
function renderAgentCard(ag, compact = false) {
  const card = el('div', undefined, 'agent-card' + (compact ? ' compact' : ''));
  const head = el('div', undefined, 'agent-card-head');
  head.append(el('strong', ag.label || ag.agent), badge(ag.state));
  card.append(head);
  const oc = ag.opencode;
  const metaParts = [];
  if (oc) {
    metaParts.push(`消息 ${oc.messages} · 片段 ${oc.parts}`);
    if (oc.last_updated) metaParts.push(`活跃于 ${formatAgo(oc.last_updated)}`);
  } else if (ag.created_at) {
    metaParts.push(`派发于 ${formatAgo(ag.created_at)}`);
  }
  if (metaParts.length) card.append(el('div', metaParts.join(' · '), 'meta'));
  if (ag.working_goal?.objective) {
    card.append(el('div', `当前目标：${ag.working_goal.objective}`, 'agent-goal'));
  }
  if (oc?.recent_events?.length) {
    const evList = el('ul', undefined, 'event-list');
    oc.recent_events.slice(compact ? -4 : -6).forEach((ev) => {
      const targetText = ev.target ? ` → ${ev.target}` : '';
      const timeText = ev.at ? ` (${formatAgo(ev.at)})` : '';
      const item = el('li', `[${ev.tool}] ${ev.status}${targetText}${timeText}`);
      if (ev.status === 'error' || ev.status === 'failed') item.className = 'error';
      evList.append(item);
    });
    card.append(evList);
  } else {
    card.append(el('div', '等待 OpenCode 工具事件记录…', 'meta'));
  }
  return card;
}
function chooseStep(run) {
  const allSteps = (run.groups || []).flatMap((g) => g.steps);
  if (allSteps.some((s) => s.id === selectedStep)) return selectedStep;
  return (
    (allSteps.find((s) => ['running', 'active', 'leased'].includes(s.state)) ||
      allSteps.find((s) => ['waiting', 'recovery_required', 'failed'].includes(s.state)))?.id ||
    allSteps[0]?.id || ''
  );
}
function evidenceText(record) {
  if (!record || typeof record !== 'object') return '未知';
  const state = {
    observed: '已观察到',
    no_change: '确认无代码变化',
    sampled: '已观察到样本',
    sampled_observed: '已观察到样本',
    sampled_no_change: '样本中无代码变化',
    none: '无记录',
    unknown: '未知',
  };
  const freshness = record.stale ? '记录可能过期' : '记录新鲜';
  const completeness = record.selection_complete === false ? '最近记录未完整核查' : '最新完整';
  return `${state[record.status] || record.status || '未知'} · ${completeness} · ${freshness} · ${record.source || '来源未知'} · ${date(record.observed_at)}`;
}
function renderTaskDetail(data) {
  const panel = $('step-panel');
  panel.replaceChildren();
  const task = data?.task;
  if (!task) {
    panel.append(el('p', '尚未查询单个任务。', 'muted'));
    return;
  }
  const title = el('div', undefined, 'detail-title');
  const heading = el('h2', task.stage_id || task.task_id || '任务详情');
  heading.tabIndex = -1;
  title.append(heading, badge(task.execution_state));
  panel.append(title);
  panel.append(el('p', `任务 ID：${task.task_id || '未知'} · 业务状态：${task.business_status || '未知'}`, 'meta'));
  panel.append(el('p', `来源：${data.source || '未知'} · 读取于 ${date(data.observed_at)}${data.stale ? ' · 可能过期' : ''}`, 'meta'));
  if (task.detail) panel.append(el('p', task.detail));
  if (task.error_code) panel.append(el('p', `错误码：${task.error_code}`, 'error'));
  if (task.head) panel.append(el('p', `HEAD：${task.head}`, 'meta'));
  if (task.paths?.length) {
    panel.append(el('h3', '记录路径'));
    const list = el('ul');
    task.paths.forEach((path) => list.append(el('li', path)));
    panel.append(list);
  }
  const refs = Object.entries(task.artifact_refs || {});
  if (refs.length) {
    panel.append(el('h3', '工件引用'));
    const list = el('ul');
    refs.forEach(([name, ref]) => list.append(el('li', `${name} · ${ref.path || '路径未知'} · ${ref.sha256 || '无摘要'}`)));
    panel.append(list);
  }
}
function renderGroupList(host, run) {
  disposeWorkflow(host);
  host.replaceChildren();
  const wrap = el('div', undefined, 'groups-container');
  for (const group of run.groups || []) {
    const d = el('details', undefined, 'group');
    const gKey = `${run.id}:${group.id}`;
    const hasLive = group.steps.some((s) => ['running', 'active', 'leased', 'failed', 'waiting'].includes(s.state));
    d.open = openGroups.has(gKey) ? openGroups.get(gKey) : hasLive;
    d.addEventListener('toggle', () => {
      if (d.isConnected) openGroups.set(gKey, d.open);
    });
    const sum = el('summary');
    const done = group.steps.filter((s) => s.state === 'succeeded').length;
    sum.append(el('span', group.label), el('span', `${done} / ${group.steps.length}`, 'group-count'));
    d.append(sum);
    for (const s of group.steps) {
      const btn = el('button', undefined, 'step-row' + (s.id === selectedStep ? ' selected' : ''));
      btn.type = 'button';
      btn.dataset.focus = `step:${s.id}`;
      btn.append(el('span', s.label), badge(s.state));
      btn.onclick = () => {
        taskDetail = null;
        revealStep = true;
        const hash = `#run=${encodeURIComponent(selectedRun)}&step=${encodeURIComponent(s.id)}`;
        if (location.hash === hash) navigate();
        else location.hash = hash;
      };
      d.append(btn);
    }
    wrap.append(d);
  }
  host.append(wrap);
}
function renderRun(run, live) {
  const allSteps = (run.groups || []).flatMap((g) => g.steps);
  const overview = el('div', undefined, 'overview');
  const title = el('div', undefined, 'overview-title');
  title.append(el('h2', run.mod_id || run.run_id), badge(run.state));
  overview.append(
    title,
    el(
      'div',
      `${run.source_version || '未知版本'} → ${run.target_version || '未知版本'} · ModPort 2.0.0 (workflow v${run.workflow_version || 1})` +
        (run.generation !== undefined && run.generation !== null ? ` · 第 ${run.generation} 代 (rev ${run.revision ?? '-'})` : '') +
        ` · ${run.run_id}`,
      'meta',
    ),
  );
  if (run.step_counts) overview.append(makeProgressBar(run.step_counts));
  const ua = run.unblock_action;
  if (ua?.can_unblock) {
    const kindLabels = {
      converge_breaker: '收敛熔断待处理',
      parked_escalated: '监督升级待处理',
      watchdog_breaker: '看门狗熔断待恢复',
      driver_interrupted: '驱动中断待恢复',
      failed: '运行失败待修复',
    };
    const draft = unblockDrafts.get(selectedRun) || {
      open: false,
      mode: '__recommended__',
      instructions: '',
    };
    unblockDrafts.set(selectedRun, draft);

    const banner = el('section', undefined, 'unblock-banner');
    banner.setAttribute('aria-label', '阻塞修复与返工操作');
    const bHead = el('div', undefined, 'unblock-banner-head');
    bHead.append(
      el('strong', kindLabels[ua.block_kind] || '当前阻塞可处理'),
      badge('waiting'),
    );
    banner.append(bHead);
    if (ua.block_reason) {
      banner.append(el('p', `阻塞原因：${ua.block_reason}`, 'meta'));
    }
    const recLabels = ua.recommended_labels?.length ? ua.recommended_labels : ua.recommended_displays || [];
    banner.append(
      el(
        'p',
        recLabels.length
          ? `推荐返工 Agent：${recLabels.join('、')}`
          : '推荐操作：重开阻塞点并拉起后台驱动继续当前步骤',
        'unblock-rec',
      ),
    );
    if (ua.recommended_instructions) {
      banner.append(el('p', `挂起前诊断／返工指令：${ua.recommended_instructions}`, 'meta unblock-inst'));
    }

    const actions = el('div', undefined, 'unblock-actions');
    const submitBtn = el('button', '', 'primary');
    submitBtn.type = 'button';
    submitBtn.dataset.focus = 'unblock-submit-recommended';
    const syncSubmitLabel = () => {
      if (draft.mode === '__resume_only__') {
        submitBtn.textContent = '仅重开并继续当前阻塞步骤';
      } else if (draft.mode !== '__recommended__') {
        const picked = (ua.available_targets || []).find((t) => t.ticket_id === draft.mode);
        submitBtn.textContent = `提交返工到所选任务（${picked?.display || draft.mode}）`;
      } else {
        submitBtn.textContent = ua.recommended_displays?.length
          ? `提交返工到推荐 Agent（${ua.recommended_displays.join(', ')}）`
          : '一键阻塞修复并继续';
      }
    };
    syncSubmitLabel();

    submitBtn.onclick = async () => {
      const targetRun = selectedRun;
      const body = {};
      const extraText = draft.instructions.trim();
      if (extraText) body.instructions = extraText;
      if (draft.mode === '__resume_only__') {
        body.resume_only = true;
      } else if (draft.mode && draft.mode !== '__recommended__') {
        body.target_ticket_ids = [draft.mode];
      }
      submitBtn.disabled = true;
      const prevText = submitBtn.textContent;
      submitBtn.textContent = '正在提交并拉起执行…';
      notice('');
      try {
        const result = await api(`/api/runs/${encodeURIComponent(targetRun)}/rework`, body);
        if (selectedRun !== targetRun) return;
        unblockDrafts.delete(targetRun);
        const targetsText = result.target_displays?.length
          ? `（目标：${result.target_displays.join('、')}）`
          : '';
        notice(
          result.driver_launched
            ? `已提交返工／恢复${targetsText}，后台驱动已拉起。`
            : `已提交返工／恢复${targetsText}，当前已有后台驱动运行。`,
        );
        if (result.run) {
          renderRun(result.run, liveDetail?.runId === targetRun ? liveDetail.value : null);
        } else {
          await refresh();
        }
      } catch (error) {
        if (error.status === 401) showLogin('会话已过期，请重新登录。');
        else notice(`提交返工失败：${error.message || '连接中断'}`);
      } finally {
        if (submitBtn.isConnected) {
          submitBtn.disabled = false;
          submitBtn.textContent = prevText;
        }
      }
    };
    actions.append(submitBtn);
    banner.append(actions);

    const custom = el('details', undefined, 'unblock-custom');
    custom.open = Boolean(draft.open);
    custom.addEventListener('toggle', () => {
      if (custom.isConnected) draft.open = custom.open;
    });
    custom.append(el('summary', '自定义返工目标或补充说明（可选）'));
    const customBody = el('div', undefined, 'unblock-custom-body');

    const targetSelect = el('select');
    targetSelect.dataset.focus = 'unblock-target';
    targetSelect.setAttribute('aria-label', '选择返工目标');
    const optRec = el('option', '默认：使用推荐方案');
    optRec.value = '__recommended__';
    const optResume = el('option', '仅重开并继续当前阻塞步骤（不回退上游）');
    optResume.value = '__resume_only__';
    targetSelect.append(optRec, optResume);
    for (const target of ua.available_targets || []) {
      const opt = el('option', `${target.label} (${labels[target.state] || target.state})`);
      opt.value = target.ticket_id;
      targetSelect.append(opt);
    }
    if ([...targetSelect.options].some((o) => o.value === draft.mode)) {
      targetSelect.value = draft.mode;
    } else {
      draft.mode = '__recommended__';
      targetSelect.value = '__recommended__';
    }
    targetSelect.onchange = () => {
      draft.mode = targetSelect.value;
      syncSubmitLabel();
    };

    const instInput = el('textarea');
    instInput.rows = 3;
    instInput.maxLength = 8000;
    instInput.dataset.focus = 'unblock-instructions';
    instInput.setAttribute('aria-label', '补充返工指令');
    instInput.placeholder = '可选：补充修复提示词（会与挂起前审查/监督诊断一并传给目标 Agent）';
    instInput.value = draft.instructions || '';
    instInput.oninput = () => {
      draft.instructions = instInput.value;
    };

    customBody.append(targetSelect, instInput);
    custom.append(customBody);
    banner.append(custom);
    overview.append(banner);
  }

  const nowSec = Date.now() / 1000;
  const elapsed = run.created_at ? formatDuration(Math.max(0, nowSec - run.created_at)) : '未知';
  const remaining = run.deadline_epoch ? formatDuration(Math.max(0, run.deadline_epoch - nowSec)) : '未设定';

  const grid = el('div', undefined, 'dashboard-grid');

  // Card 1: Progress & Evidence
  const cardProgress = el('section', undefined, 'dash-card');
  const tokenLine = formatTokenSummary(run.token_usage);
  cardProgress.append(
    el('h3', '迁移节奏与最近产物'),
    el(
      'p',
      (run.active_steps || []).length
        ? `当前进行：${run.active_steps.join('、')}`
        : run.state === 'succeeded'
          ? '工作流执行已结束'
          : '暂无活动步骤',
      'activity',
    ),
    el('p', `已运行：${elapsed} · 剩余总预算时长：${remaining} · 业务验收：${acceptanceLabel(run.acceptance_status)}`, 'meta'),
    ...(tokenLine ? [el('p', tokenLine, 'meta')] : []),
    el('p', `最近代码变化：${evidenceText(run.last_code_change)}`, 'meta'),
    el('p', `最近验证：${evidenceText(run.last_successful_authenticated_verification)}`, 'meta'),
  );
  if (run.token_usage?.by_role?.length) {
    const roleDet = el('details', undefined, 'recent-agents');
    roleDet.append(el('summary', `按角色 Token／缓存／推理明细 (${run.token_usage.by_role.length})`));
    const roleList = el('ul', undefined, 'event-list');
    run.token_usage.by_role.slice(0, 12).forEach((item) => {
      const detail = typeof item.total_input_tokens === 'number'
        ? `缓存命中 ${formatTokens(item.cache_read_input_tokens)} (${formatPct(item.cache_hit_ratio)}) · 推理 ${formatTokens(item.reasoning_tokens)} / 输出 ${formatTokens(item.output_tokens)} (${formatPct(item.reasoning_ratio)})`
        : '未拆分细分';
      roleList.append(
        el(
          'li',
          `${item.role}：${formatTokens(item.total_tokens)} tokens (${item.calls || 0} 次 / ${item.model_turns || 0} 轮) · ${detail}`,
        ),
      );
    });
    roleDet.append(roleList);
    cardProgress.append(roleDet);
  }

  // Card 2: Supervision & Watchdog & Query
  const cardHealth = el('section', undefined, 'dash-card');
  const waitStatusMap = {
    open: 'open（活跃等待中）',
    historical_open: '历史未释放（实例已停止）',
    none: 'none（无等待）',
    unknown: '未知',
  };
  const waitLabel = waitStatusMap[run.current_wait?.status] || run.current_wait?.status || '未知';
  cardHealth.append(
    el('h3', '宿主监督与当前等待'),
    el('p', `执行驱动 (Driver)：${driverSummary(run.runner_health)}`, 'meta'),
    el('p', `独立看门狗 (Watchdog)：${watchdogSummary(live?.watchdog || run.watchdog_health)}`, 'meta'),
    el(
      'p',
      `当前等待：${waitLabel} · ${run.current_wait?.source || '来源未知'} · ${date(run.current_wait?.observed_at)}`,
      'meta',
    ),
  );
  if (run.current_wait?.detail) cardHealth.append(el('p', run.current_wait.detail, 'muted'));
  if (live?.incidents?.length) {
    const openIncidents = live.incidents.filter((inc) => inc.custody_open && !inc.historical);
    const closedIncidents = live.incidents.filter((inc) => !inc.custody_open || inc.historical);
    if (openIncidents.length) {
      const incList = el('ul', undefined, 'event-list');
      openIncidents.slice(0, 8).forEach((inc) => {
        incList.append(el('li', `[活跃 · ${inc.status}] ${inc.target_task_id || inc.scope_key} · ${inc.reason || ''}`));
      });
      cardHealth.append(el('div', `活跃监督事件 (${openIncidents.length})：`, 'meta'), incList);
    }
    if (closedIncidents.length) {
      const histDet = el('details', undefined, 'recent-agents');
      histDet.append(el('summary', `历史／已结案监督记录 (${closedIncidents.length})`));
      const histList = el('ul', undefined, 'event-list');
      closedIncidents.slice(0, 8).forEach((inc) => {
        const tag = inc.raw_custody_open && inc.historical ? `已停用封存 · ${inc.status}` : inc.status;
        histList.append(el('li', `[${tag}] ${inc.target_task_id || inc.scope_key} · ${inc.reason || ''}`));
      });
      histDet.append(histList);
      cardHealth.append(histDet);
    }
  }
  const taskForm = el('form', undefined, 'task-query');
  const taskInput = el('input');
  taskInput.type = 'text';
  taskInput.maxLength = 256;
  taskInput.required = true;
  taskInput.value = taskQueryValue;
  taskInput.dataset.focus = 'task-id-query';
  taskInput.placeholder = '输入 SDK task ID 查详情';
  taskInput.setAttribute('aria-label', 'SDK task ID');
  taskInput.oninput = () => {
    taskQueryValue = taskInput.value;
  };
  const taskButton = el('button', '查询任务');
  taskButton.type = 'submit';
  taskForm.append(taskInput, taskButton);
  taskForm.onsubmit = async (event) => {
    event.preventDefault();
    taskButton.disabled = true;
    const targetRun = selectedRun;
    const targetTask = taskInput.value;
    try {
      const result = await api(`/api/runs/${encodeURIComponent(targetRun)}/tasks/${encodeURIComponent(targetTask)}`);
      if (selectedRun !== targetRun) return;
      taskDetail = { runId: targetRun, value: result };
      renderTaskDetail(result);
    } catch (error) {
      notice(error.status === 401 ? '会话已过期，请重新登录。' : `任务详情读取失败：${error.message || '连接中断'}`);
    } finally {
      taskButton.disabled = false;
    }
  };
  cardHealth.append(taskForm);

  // Card 3: Live MountedAgents / OpenCode activity
  const cardAgents = el('section', undefined, 'dash-card');
  const activeAgents = live?.active_agents || [];
  const recentAgents = live?.recent_agents || [];
  cardAgents.append(el('h3', `实时 Agent 会话（活跃 ${activeAgents.length}）`));
  if (activeAgents.length) {
    activeAgents.forEach((ag) => cardAgents.append(renderAgentCard(ag)));
  } else {
    cardAgents.append(el('p', '当前无正在执行的 OpenCode 会话（可能正在运行确定性构建/环境步骤）。', 'meta'));
  }
  if (recentAgents.length) {
    const det = el('details', undefined, 'recent-agents');
    det.append(el('summary', `最近已完成会话 (${recentAgents.length})`));
    recentAgents.slice(0, 5).forEach((ag) => det.append(renderAgentCard(ag, true)));
    cardAgents.append(det);
  }

  grid.append(cardProgress, cardHealth, cardAgents);
  overview.append(grid);
  if (run.detail_pending) overview.append(el('p', run.error || '正在读取运行详情…', 'notice'));
  else if (run.error) overview.append(el('p', run.error, 'error'));

  const viewBar = el('div', undefined, 'view-switcher');
  const bTopo = el('button', '拓扑依赖图', 'switch-btn' + (viewMode === 'topo' ? ' active' : ''));
  bTopo.type = 'button';
  bTopo.onclick = () => {
    viewMode = 'topo';
    renderRun(run, live);
  };
  const bGroups = el('button', '阶段分组列表', 'switch-btn' + (viewMode === 'groups' ? ' active' : ''));
  bGroups.type = 'button';
  bGroups.onclick = () => {
    viewMode = 'groups';
    renderRun(run, live);
  };
  viewBar.append(bTopo, bGroups);
  overview.append(viewBar);

  $('run-overview').replaceChildren(overview);
  if (viewMode === 'groups') {
    renderGroupList($('stages'), run);
  } else {
    renderWorkflow($('stages'), allSteps, selectedRun, selectedStep, (id) => {
      taskDetail = null;
      revealStep = true;
      const hash = `#run=${encodeURIComponent(selectedRun)}&step=${encodeURIComponent(id)}`;
      if (location.hash === hash) navigate();
      else location.hash = hash;
    }, badge);
  }
  if (taskDetail?.runId === selectedRun) renderTaskDetail(taskDetail.value);
  else renderPanel(allSteps.find((s) => s.id === selectedStep), live);
}
async function refresh() {
  if (!loggedIn || busy) return;
  clearTimeout(timer);
  busy = true;
  $('refresh').disabled = true;
  const version = epoch;
  try {
    const data = await api(
      selectedRun ? `/api/runs/${encodeURIComponent(selectedRun)}` : '/api/runs',
    );
    if (version !== epoch) return;
    let nextStep = '';
    if (selectedRun) {
      if (!evidenceDetail || evidenceDetail.runId !== selectedRun ||
          Date.now() - evidenceDetail.fetchedAt > 30000) {
        try {
          const value = await api(`/api/runs/${encodeURIComponent(selectedRun)}/evidence`);
          if (version !== epoch) return;
          evidenceDetail = { runId: selectedRun, fetchedAt: Date.now(), value };
        } catch (_error) {
          evidenceDetail = { runId: selectedRun, fetchedAt: Date.now(), value: null };
        }
      }
      if (!liveDetail || liveDetail.runId !== selectedRun || Date.now() - liveDetail.fetchedAt > 2000) {
        try {
          const value = await api(`/api/runs/${encodeURIComponent(selectedRun)}/live`);
          if (version !== epoch) return;
          liveDetail = { runId: selectedRun, fetchedAt: Date.now(), value };
        } catch (_error) {
          // Non-fatal: keep previous live snapshot
        }
      }
      if (evidenceDetail?.runId === selectedRun && evidenceDetail.value) {
        const evidence = evidenceDetail.value;
        const sameRevision = evidence.revision != null &&
          (data.revision != null || data.execution?.revision != null) &&
          evidence.revision === (data.revision ?? data.execution?.revision);
        for (const field of ['last_code_change', 'last_successful_authenticated_verification']) {
          const record = evidence[field];
          if (record && typeof record === 'object') {
            data[field] = {
              ...record,
              stale: !!record.stale || !!evidence.stale || !sameRevision,
              selection_complete: record.selection_complete === true && sameRevision && !evidence.stale,
            };
          }
        }
        if (sameRevision && evidence.current_wait) {
          data.current_wait = evidence.current_wait;
        }
      }
      nextStep = (data.groups || []).length ? chooseStep(data) : '';
      if (nextStep) {
        const step = await api(
          `/api/runs/${encodeURIComponent(selectedRun)}/steps/${encodeURIComponent(nextStep)}`,
        );
        if (version !== epoch) return;
        for (const group of data.groups) {
          group.steps = group.steps.map((item) => item.id === nextStep ? step : item);
        }
      }
    }
    const focusKey = document.activeElement?.dataset.focus;
    const selectionRange =
      focusKey === 'unblock-instructions' && document.activeElement
        ? [document.activeElement.selectionStart, document.activeElement.selectionEnd]
        : null;
    const scroll = window.scrollY;
    notice(data.stale ? data.error || '暂时无法刷新，正在显示上次读取的进度。' : '');
    if (selectedRun) {
      selectedStep = nextStep;
      renderRun(data, liveDetail?.runId === selectedRun ? liveDetail.value : null);
    } else renderList(data.runs);
    const rateLabel = autoRefresh ? '每 3 秒自动刷新' : '已暂停自动刷新';
    $('freshness').textContent = selectedRun && !data.observed_at
      ? `尚无有效进度 · ${rateLabel}`
      : `更新于 ${date(data.observed_at || Date.now() / 1000)} · ${rateLabel}`;
    if (focusKey) {
      const b = [...document.querySelectorAll('[data-focus]')].find(
        (n) => n.dataset.focus === focusKey,
      );
      b?.focus({ preventScroll: true });
      if (selectionRange && b && typeof b.setSelectionRange === 'function') {
        b.setSelectionRange(selectionRange[0], selectionRange[1]);
      }
    }
    if (revealStep && selectedRun && window.matchMedia('(max-width:800px)').matches) {
      const heading = $('step-panel').querySelector('h2');
      heading?.focus({ preventScroll: true });
      $('step-panel').scrollIntoView({ block: 'start' });
    } else window.scrollTo(0, scroll);
    revealStep = false;
  } catch (error) {
    if (version !== epoch) return;
    if (error.status === 401) showLogin('会话已过期，请重新登录。');
    else notice(`${error.message || '连接中断'}。保留上次内容，稍后自动重试。`);
  } finally {
    busy = false;
    $('refresh').disabled = false;
    if (loggedIn && autoRefresh) timer = setTimeout(refresh, version === epoch ? 3000 : 0);
  }
}
function navigate() {
  const params = new URLSearchParams(location.hash.slice(1));
  const next = params.get('run') || '';
  const changed = next !== selectedRun;
  selectedRun = next;
  selectedStep = params.get('step') || '';
  epoch++;
  $('run-list').hidden = !!selectedRun;
  $('run-detail').hidden = !selectedRun;
  $('page-title').textContent = selectedRun ? '运行详情与实时监控' : '全部迁移运行';
  if (changed) {
    taskDetail = null;
    evidenceDetail = null;
    liveDetail = null;
    taskQueryValue = '';
    $('run-overview').replaceChildren();
    disposeWorkflow($('stages'));
    $('stages').replaceChildren();
    renderPanel(null);
  }
  notice();
  refresh();
}
$('login-form').onsubmit = async (event) => {
  event.preventDefault();
  const button = event.submitter || $('login-form').querySelector('button[type="submit"]');
  button.disabled = true;
  $('login-error').textContent = '';
  try {
    await api('/api/login', { password: $('password').value });
    $('password').value = '';
    showWorkspace();
    navigate();
  } catch (error) {
    $('login-error').textContent = error.message;
  } finally {
    button.disabled = false;
  }
};
$('toggle-password').onclick = () => {
  const visible = $('password').type === 'password';
  $('password').type = visible ? 'text' : 'password';
  $('toggle-password').textContent = visible ? '隐藏' : '显示';
  $('toggle-password').setAttribute('aria-label', visible ? '隐藏密码' : '显示密码');
  $('toggle-password').setAttribute('aria-pressed', String(visible));
};
$('logout').onclick = async () => {
  try {
    await api('/api/logout', {});
    showLogin();
  } catch (error) {
    notice('退出失败，请重试。');
  }
};
$('toggle-auto').onclick = () => {
  autoRefresh = !autoRefresh;
  $('toggle-auto').textContent = autoRefresh ? '自动刷新：开' : '自动刷新：关';
  $('toggle-auto').setAttribute('aria-pressed', String(autoRefresh));
  clearTimeout(timer);
  if (autoRefresh && loggedIn) refresh();
};
$('refresh').onclick = refresh;
window.addEventListener('hashchange', navigate);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && autoRefresh) refresh();
});
(async () => {
  try {
    await api('/api/session');
    showWorkspace();
    navigate();
  } catch (error) {
    showLogin(error.status === 401 ? '' : '暂时无法连接服务，请稍后重试。');
  }
})();