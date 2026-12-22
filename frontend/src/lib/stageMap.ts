import type { GraphArtifactRef, GraphNode, RunDetail, StageItem } from '../api/types';

export type RailPhaseId = 'preparation' | 'planning' | 'coding' | 'verification' | 'delivery';
export type WorkbenchPhaseId = 'bootstrap' | RailPhaseId;

export const BOOTSTRAP_NODE0_ID = 'node0.bootstrap';

export const RAIL_PHASES: readonly RailPhaseId[] = [
  'preparation',
  'planning',
  'coding',
  'verification',
  'delivery',
] as const;

export type NormalizedTaskState = 'running' | 'blocked' | 'failed' | 'completed' | 'queued' | 'pending' | 'cancelled';

export interface WorkbenchTask {
  id: string;
  stageId: string;
  phase: WorkbenchPhaseId;
  label: string;
  objective: string | null;
  state: NormalizedTaskState;
  displayState?: 'waiting' | 'launching';
  detail: string;
  errorCode: string | null;
  attempts: number;
  activeAgents: number;
  dependencies: string[];
  paths: string[];
  artifacts: GraphArtifactRef[];
  updatedAt: number | null;
  reworked?: boolean;
  reworkedByTaskId?: string | null;
  seriesKey?: string | null;
  rawState?: string | null;
}

const PREPARATION_STAGES = new Set([
  'source',
  'environment',
  'env_prepare',
  'build_prepare',
  'codemod_prepare',
  'codemod',
  'skill_lookup',
  'skill_resolve',
  'skill_diff',
  'skill_review',
  'skill_publish',
  'mod_scan',
  'background',
  'preparation',
  'project_init',
  'early_compile',
  'baseline_build',
  'probe_prepare_pipeline',
  'probe_prepare',
  'probe_adapter',
  'probe_validate',
  'probe_lock',
  'test_prepare',
  'test_prepare_check',
]);

const PLANNING_STAGES = new Set([
  'architect',
  'compile_inventory',
  'plan_lock',
  'mod_analysis',
  'research_cleanup',
  'behavior_extract',
  'behavior_review',
  'behavior_freeze',
  'contract_draft',
  'contract_verify',
  'contract_review',
  'contract_freeze',
  'migration_inventory',
  'migration_plan',
  'migration_tasks',
  'parallel_review',
]);

const CODING_STAGES = new Set([
  'coder',
  'implementation',
  'goal_prepare',
  'development_integrate',
  'target_integrate_build',
  'code_cleanup',
]);

const VERIFICATION_STAGES = new Set([
  'target_verify',
  'target_build',
  'code_review',
  'acceptance_preflight',
  'acceptance_build',
  'client_smoke',
  'gap_review',
  'final_cleanup',
  'test_design',
  'test_review',
  'test_assemble',
  'test_execute',
  'artifact_test_design',
  'artifact_test_execute',
  'artifact_test_report',
]);

export function phaseForStage(stageId: string | null | undefined): RailPhaseId {
  const s = (stageId || '').trim();
  if (s === 'delivery') return 'delivery';
  if (CODING_STAGES.has(s)) return 'coding';
  if (VERIFICATION_STAGES.has(s) || s.startsWith('acceptance_') || s.startsWith('client_') || s.startsWith('artifact_')) {
    return 'verification';
  }
  if (PLANNING_STAGES.has(s)) return 'planning';
  if (PREPARATION_STAGES.has(s)) return 'preparation';
  return 'coding';
}

export function normalizeState(raw: string | null | undefined): NormalizedTaskState {
  switch (raw) {
    case 'running':
    case 'launching':
      return 'running';
    case 'failed':
    case 'dead':
    case 'timed_out':
    case 'rejected':
      return 'failed';
    case 'blocked':
    case 'waiting':
    case 'recovery_required':
      return 'blocked';
    case 'succeeded':
    case 'completed':
    case 'superseded':
      return 'completed';
    case 'queued':
    case 'leased':
    case 'pending_dispatch':
      return 'queued';
    case 'cancelled':
      return 'cancelled';
    default:
      return 'pending';
  }
}

export function isFaultState(state: NormalizedTaskState): boolean {
  return state === 'failed' || state === 'blocked';
}

const EPOCH_ATTEMPT_RE = /^([A-Za-z0-9_]+)\.e(\d+)_([ar])(\d+)$/;
const HASH_ATTEMPT_RE = /^(.+)#(\d+)$/;

function parseTaskSeries(id: string): { seriesKey: string; order: [number, number] } | null {
  const ea = id.match(EPOCH_ATTEMPT_RE);
  if (ea) {
    return { seriesKey: ea[1], order: [Number(ea[2]), Number(ea[4])] };
  }
  const h = id.match(HASH_ATTEMPT_RE);
  if (h) {
    return { seriesKey: h[1], order: [0, Number(h[2])] };
  }
  return null;
}

export function markReworkedTasks(tasks: WorkbenchTask[]): WorkbenchTask[] {
  const cloned = tasks.map((tk) => ({
    ...tk,
    reworked: false,
    reworkedByTaskId: null as string | null,
    seriesKey: null as string | null,
  }));
  const parsedById = new Map<string, { seriesKey: string; order: [number, number] }>();
  const seriesKeys = new Set<string>();
  for (const tk of cloned) {
    const parsed = parseTaskSeries(tk.id);
    if (parsed) {
      parsedById.set(tk.id, parsed);
      seriesKeys.add(parsed.seriesKey);
    }
  }

  const groups = new Map<string, Array<{ task: WorkbenchTask; order: [number, number] }>>();
  for (const tk of cloned) {
    let parsed = parsedById.get(tk.id);
    if (!parsed && seriesKeys.has(tk.id)) {
      parsed = { seriesKey: tk.id, order: [-1, 0] };
    }
    if (!parsed) continue;
    const list = groups.get(parsed.seriesKey) ?? [];
    list.push({ task: tk, order: parsed.order });
    groups.set(parsed.seriesKey, list);
  }

  for (const [seriesKey, group] of groups.entries()) {
    if (group.length < 2) continue;
    group.sort((a, b) => a.order[0] - b.order[0] || a.order[1] - b.order[1]);
    const latest = group[group.length - 1].task;
    for (let i = 0; i < group.length - 1; i += 1) {
      const entry = group[i].task;
      if (
        entry.state === 'failed' ||
        entry.state === 'cancelled' ||
        entry.state === 'blocked' ||
        entry.rawState === 'superseded'
      ) {
        entry.reworked = true;
        entry.reworkedByTaskId = latest.id;
        entry.seriesKey = seriesKey;
      }
    }
  }

  const probeLockTask = cloned.find(
    (tk) =>
      tk.stageId === 'probe_lock' &&
      (tk.state === 'completed' || tk.state === 'running' || tk.state === 'queued'),
  );
  const hasActiveProbeAdapter = cloned.some(
    (tk) =>
      tk.stageId === 'probe_adapter' &&
      (tk.state === 'running' || tk.state === 'queued' || tk.state === 'completed'),
  );
  const activeProbePrepareTask = cloned.find(
    (tk) => tk.stageId === 'probe_prepare' && (tk.state === 'running' || tk.state === 'queued'),
  );
  const completedEnvTask = cloned.find(
    (tk) => tk.stageId === 'environment' && tk.state === 'completed',
  );

  for (const tk of cloned) {
    if (tk.stageId === 'probe_adapter' && (tk.state === 'failed' || tk.state === 'cancelled')) {
      if (probeLockTask) {
        tk.reworked = true;
        tk.reworkedByTaskId = probeLockTask.id;
      } else if (!hasActiveProbeAdapter && activeProbePrepareTask) {
        tk.reworked = true;
        tk.reworkedByTaskId = activeProbePrepareTask.id;
      }
    }
    if (
      tk.stageId === 'environment_repair' &&
      (tk.state === 'failed' || tk.state === 'cancelled') &&
      completedEnvTask
    ) {
      tk.reworked = true;
      tk.reworkedByTaskId = completedEnvTask.id;
    }
    if (tk.rawState === 'superseded') {
      tk.reworked = true;
    }
  }

  return cloned;
}

export function extractWorkbenchTasks(run: RunDetail | null | undefined): WorkbenchTask[] {
  if (!run) return [];
  const byId = new Map<string, WorkbenchTask>();

  const stageItems: StageItem[] = [];
  if (run.stages) {
    for (const grp of Object.values(run.stages)) {
      if (grp?.items) stageItems.push(...grp.items);
    }
  }
  const stageItemById = new Map<string, StageItem>();
  for (const item of stageItems) {
    stageItemById.set(item.id, item);
  }

  const graphNodes: GraphNode[] = run.graph ?? [];
  for (const node of graphNodes) {
    const paired = stageItemById.get(node.id);
    const stageId = node.stage_id || paired?.stage_id || node.id.split('.')[0] || 'coder';
    const raw = node.state || paired?.state;
    const norm = normalizeState(raw);
    byId.set(node.id, {
      id: node.id,
      stageId,
      phase: phaseForStage(stageId),
      label: node.label || paired?.label || node.id,
      objective: node.objective ?? null,
      state: norm,
      displayState: raw === 'waiting' || raw === 'launching' ? raw : undefined,
      detail: node.detail || paired?.detail || '',
      errorCode: node.error_code ?? null,
      attempts: node.attempt_count || paired?.attempts || 0,
      activeAgents: paired?.active_agents ?? (norm === 'running' ? 1 : 0),
      dependencies: node.dependencies ?? [],
      paths: node.paths ?? [],
      artifacts: node.artifacts ?? [],
      updatedAt: node.updated_at ?? null,
      rawState: raw ?? null,
    });
  }

  for (const item of stageItems) {
    if (byId.has(item.id)) continue;
    const stageId = item.stage_id || item.id.split('.')[0] || 'preparation';
    const raw = item.state;
    const norm = normalizeState(raw);
    byId.set(item.id, {
      id: item.id,
      stageId,
      phase: phaseForStage(stageId),
      label: item.label || item.id,
      objective: null,
      state: norm,
      displayState: raw === 'waiting' || raw === 'launching' ? raw : undefined,
      detail: item.detail || '',
      errorCode: null,
      attempts: item.attempts ?? 0,
      activeAgents: item.active_agents ?? (norm === 'running' ? 1 : 0),
      dependencies: [],
      paths: [],
      artifacts: [],
      updatedAt: null,
      rawState: raw ?? null,
    });
  }

  return markReworkedTasks(Array.from(byId.values()));
}

export function computePhaseStates(
  run: RunDetail | null | undefined,
  tasks: WorkbenchTask[],
): Record<RailPhaseId, NormalizedTaskState> {
  const result: Record<RailPhaseId, NormalizedTaskState> = {
    preparation: 'pending',
    planning: 'pending',
    coding: 'pending',
    verification: 'pending',
    delivery: 'pending',
  };
  for (const phase of RAIL_PHASES) {
    const members = tasks.filter((t) => t.phase === phase);
    if (!members.length) continue;
    const activeMembers = members.filter((t) => !t.reworked);
    const effective = activeMembers.length > 0 ? activeMembers : members;
    if (effective.some((t) => t.state === 'failed')) result[phase] = 'failed';
    else if (effective.some((t) => t.state === 'blocked')) result[phase] = 'blocked';
    else if (effective.some((t) => t.state === 'running')) result[phase] = 'running';
    else if (effective.some((t) => t.state === 'queued')) result[phase] = 'queued';
    else if (effective.every((t) => t.state === 'completed')) result[phase] = 'completed';
  }
  const runStatus = run?.status || run?.state;
  if (runStatus === 'succeeded' || run?.delivery?.all_hard_gates_passed) {
    result.delivery = 'completed';
  } else if (run?.delivery?.gates?.some((g) => g.status === 'failed')) {
    result.delivery = 'failed';
  }
  return result;
}

export function isBootstrapPhaseVisible(
  run: RunDetail | null | undefined,
  workflowTasks: WorkbenchTask[],
): boolean {
  if (!run || workflowTasks.length > 0) return false;
  const runStatus = run.status || run.state || '';
  if (
    runStatus === 'preparing' ||
    runStatus === 'preparing_workspace' ||
    runStatus === 'submitting' ||
    runStatus === 'launching' ||
    runStatus === 'abandoned'
  ) {
    return true;
  }
  return Boolean(run.bootstrap?.active || run.bootstrap?.error);
}

export function buildBootstrapNode0Task(
  run: RunDetail,
  labels: { title: string; objective: string; fallbackDetail: string },
): WorkbenchTask {
  const runStatus = run.status || run.state || 'preparing';
  const boot = run.bootstrap;
  const steps = boot?.steps ?? [];
  const logs = boot?.logs ?? [];
  const hasError =
    runStatus === 'abandoned' ||
    Boolean(boot?.error) ||
    Boolean(run.error) ||
    steps.some((st) => st.state === 'failed');

  const lastLog = logs.length > 0 ? logs[logs.length - 1] : null;
  const activeStep =
    steps.find((st) => st.state === 'failed') ??
    steps.find((st) => st.state === 'running') ??
    steps[steps.length - 1];
  const detail =
    (hasError ? boot?.error || run.error : null) ||
    lastLog?.text ||
    activeStep?.detail ||
    labels.fallbackDetail;

  return {
    id: BOOTSTRAP_NODE0_ID,
    stageId: 'bootstrap',
    phase: 'bootstrap',
    label: labels.title,
    objective: labels.objective,
    state: hasError ? 'failed' : 'running',
    detail,
    errorCode: hasError ? 'bootstrap_failed' : null,
    attempts: 1,
    activeAgents: hasError ? 0 : 1,
    dependencies: [],
    paths: ['.modport/sdk/.sdk/git/repo.git', '.modport/sdk/state.sqlite3', 'run.json'],
    artifacts: [],
    updatedAt: lastLog?.timestamp ?? activeStep?.updated_at ?? run.observed_at ?? null,
  };
}

export function defaultActivePhase(
  run: RunDetail | null | undefined,
  phaseStates: Record<RailPhaseId, NormalizedTaskState>,
): RailPhaseId {
  const runStatus = run?.status || run?.state;
  if (runStatus === 'succeeded') return 'delivery';
  for (const phase of ['coding', 'verification', 'planning', 'preparation', 'delivery'] as const) {
    if (phaseStates[phase] === 'failed' || phaseStates[phase] === 'blocked') return phase;
  }
  for (const phase of ['verification', 'coding', 'planning', 'preparation', 'delivery'] as const) {
    if (phaseStates[phase] === 'running' || phaseStates[phase] === 'queued') return phase;
  }
  if (run?.delivery && ((run.delivery.passed_gates ?? 0) > 0 || (run.delivery.jars?.length ?? 0) > 0)) {
    return 'delivery';
  }
  for (const phase of RAIL_PHASES) {
    if (phaseStates[phase] !== 'completed') return phase;
  }
  return 'preparation';
}

export interface MixinDiffHint {
  removed: string;
  added: string;
}

export function extractMixinDiff(task: WorkbenchTask, run: RunDetail | null | undefined): MixinDiffHint | null {
  const mismatches = run?.delivery?.mixin_mismatches;
  if (Array.isArray(mismatches) && mismatches.length > 0) {
    const first = mismatches[0] as Record<string, unknown>;
    if (first && typeof first === 'object') {
      const target = String(first.target ?? first.expected ?? first.method ?? '');
      const suggestion = String(first.suggestion ?? first.actual ?? first.replacement ?? '');
      if (target) {
        return {
          removed: target,
          added: suggestion || 'NeoForge Event / updated 26.1 descriptor',
        };
      }
    }
  }
  if (task.errorCode === 'mixin_target_mismatch' || /mixin/i.test(task.detail)) {
    const targetMatch = task.detail.match(/([A-Za-z0-9_$.]+#[A-Za-z0-9_]+(?:\([^)]*\)[A-Za-z0-9_/;[\]]*)?)/);
    const strat = run?.unblock_action?.recommended_instructions || '';
    const eventMatch = strat.match(/([A-Z][A-Za-z0-9]+Event)/);
    if (targetMatch) {
      return {
        removed: targetMatch[1],
        added: eventMatch ? `Use ${eventMatch[1]}` : 'Update target descriptor or replace with NeoForge event',
      };
    }
  }
  return null;
}

export function isTerminalRunStatus(status: string | null | undefined): boolean {
  return status === 'succeeded' || status === 'failed' || status === 'cancelled';
}
