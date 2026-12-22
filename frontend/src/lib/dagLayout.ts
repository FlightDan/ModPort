import dagre from '@dagrejs/dagre';
import type { Edge, Node } from '@xyflow/react';
import {
  isFaultState,
  markReworkedTasks,
  type NormalizedTaskState,
  type WorkbenchTask,
} from './stageMap';

export const DAG_NODE_WIDTH = 236;
export const DAG_NODE_HEIGHT = 82;
const DAG_FOLDED_BADGE_EXTRA_HEIGHT = 22;

export interface FoundryNodeData extends Record<string, unknown> {
  task: WorkbenchTask;
  selected: boolean;
  layer: number;
  reworkedHistory?: WorkbenchTask[];
}

export type FoundryFlowNode = Node<FoundryNodeData, 'foundryTask'>;

export interface DagLayoutResult {
  nodes: FoundryFlowNode[];
  edges: Edge[];
  focusNodeId: string | null;
  activeNodeIds: string[];
  reworkedCount: number;
}

export interface DagThemeColors {
  running: string;
  fault: string;
  waiting?: string;
  defaultEdge: string;
}

const DEFAULT_DAG_COLORS: DagThemeColors = {
  running: '#4ba391',
  fault: '#c95c57',
  defaultEdge: '#3d403d',
};

function edgeColorForState(state: NormalizedTaskState, colors: DagThemeColors): string {
  if (state === 'running') return colors.running;
  if (state === 'failed') return colors.fault;
  if (state === 'blocked' || state === 'queued') return colors.waiting ?? 'var(--boundary-brass)';
  return colors.defaultEdge;
}

export function buildDagLayout(
  tasks: WorkbenchTask[],
  selectedTaskId: string | null,
  colors: DagThemeColors = DEFAULT_DAG_COLORS,
  options?: { showReworked?: boolean },
): DagLayoutResult {
  if (!tasks.length) {
    return { nodes: [], edges: [], focusNodeId: null, activeNodeIds: [], reworkedCount: 0 };
  }

  const annotated = markReworkedTasks(tasks);
  const showReworked = options?.showReworked ?? false;
  const annotatedById = new Map<string, WorkbenchTask>();
  for (const task of annotated) {
    annotatedById.set(task.id, task);
  }
  const reworkedAll = annotated.filter((t) => t.reworked);

  const replacementMap = new Map<string, string>();
  const reworkedHistoryByTarget = new Map<string, WorkbenchTask[]>();
  if (!showReworked) {
    for (const task of reworkedAll) {
      let curId = task.reworkedByTaskId ?? null;
      const visited = new Set<string>([task.id]);
      let resolvedId: string | null = null;
      while (curId && !visited.has(curId)) {
        visited.add(curId);
        const candidate = annotatedById.get(curId);
        if (!candidate) break;
        if (!candidate.reworked) {
          resolvedId = candidate.id;
          break;
        }
        curId = candidate.reworkedByTaskId ?? null;
      }
      if (resolvedId) {
        replacementMap.set(task.id, resolvedId);
        const list = reworkedHistoryByTarget.get(resolvedId) ?? [];
        list.push(task);
        reworkedHistoryByTarget.set(resolvedId, list);
      }
    }
  }

  const visibleTasks = showReworked
    ? annotated
    : annotated.filter((t) => !replacementMap.has(t.id));

  const g = new dagre.graphlib.Graph();
  g.setDefaultEdgeLabel(() => ({}));
  g.setGraph({
    rankdir: 'LR',
    nodesep: 28,
    ranksep: 72,
    marginx: 24,
    marginy: 24,
  });

  const taskMap = new Map<string, WorkbenchTask>();
  const heightMap = new Map<string, number>();
  for (const task of visibleTasks) {
    taskMap.set(task.id, task);
    const hasFolded = !showReworked && (reworkedHistoryByTarget.get(task.id)?.length ?? 0) > 0;
    const height = hasFolded ? DAG_NODE_HEIGHT + DAG_FOLDED_BADGE_EXTRA_HEIGHT : DAG_NODE_HEIGHT;
    heightMap.set(task.id, height);
    g.setNode(task.id, { width: DAG_NODE_WIDTH, height });
  }

  const rawEdges: Array<{ source: string; target: string }> = [];
  const seenEdges = new Set<string>();
  for (const task of visibleTasks) {
    for (const dep of task.dependencies) {
      const resolvedDep = replacementMap.get(dep) ?? dep;
      if (!taskMap.has(resolvedDep) || resolvedDep === task.id) continue;
      const key = `${resolvedDep}->${task.id}`;
      if (seenEdges.has(key)) continue;
      seenEdges.add(key);
      g.setEdge(resolvedDep, task.id);
      rawEdges.push({ source: resolvedDep, target: task.id });
    }
  }

  dagre.layout(g);

  // Compute distinct sorted X ranks to assign 1-based visual layer numbers.
  const distinctXs = Array.from(
    new Set(
      visibleTasks.map((t) => {
        const pos = g.node(t.id);
        return Math.round((pos?.x ?? 0) / 10) * 10;
      }),
    ),
  ).sort((a, b) => a - b);

  const nodes: FoundryFlowNode[] = visibleTasks.map((task) => {
    const height = heightMap.get(task.id) ?? DAG_NODE_HEIGHT;
    const pos = g.node(task.id) ?? { x: DAG_NODE_WIDTH / 2, y: height / 2 };
    const roundedX = Math.round(pos.x / 10) * 10;
    const layer = Math.max(1, distinctXs.indexOf(roundedX) + 1);
    const history = reworkedHistoryByTarget.get(task.id);
    return {
      id: task.id,
      type: 'foundryTask',
      position: {
        x: Math.round(pos.x - DAG_NODE_WIDTH / 2),
        y: Math.round(pos.y - height / 2),
      },
      data: {
        task,
        selected: task.id === selectedTaskId,
        layer,
        ...(history && history.length > 0 ? { reworkedHistory: history } : {}),
      },
    };
  });

  const edges: Edge[] = rawEdges.map(({ source, target }) => {
    const targetTask = taskMap.get(target);
    if (targetTask?.reworked) {
      return {
        id: `${source}__${target}`,
        source,
        target,
        type: 'bezier',
        animated: false,
        style: {
          stroke: colors.defaultEdge,
          strokeWidth: 1.1,
          strokeDasharray: '4 3',
        },
      };
    }
    const state = targetTask?.state ?? 'pending';
    const isActiveEdge = state === 'running' || isFaultState(state);
    return {
      id: `${source}__${target}`,
      source,
      target,
      type: 'bezier',
      animated: state === 'running',
      style: {
        stroke: edgeColorForState(state, colors),
        strokeWidth: isActiveEdge ? 1.8 : 1.2,
      },
    };
  });

  const candidates = visibleTasks.filter((t) => !t.reworked);
  const pool = candidates.length > 0 ? candidates : visibleTasks;
  const running = pool.filter((t) => t.state === 'running');
  const faults = pool.filter((t) => isFaultState(t.state));
  const queued = pool.filter((t) => t.state === 'queued');
  const activeNodeIds = (running.length > 0 ? running : faults.length > 0 ? faults : queued).map((t) => t.id);
  const focusNode = running[running.length - 1] ?? faults[0] ?? queued[0] ?? pool[pool.length - 1] ?? null;

  return {
    nodes,
    edges,
    focusNodeId: focusNode?.id ?? null,
    activeNodeIds,
    reworkedCount: reworkedAll.length,
  };
}
