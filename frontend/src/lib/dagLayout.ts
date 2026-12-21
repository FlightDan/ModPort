import dagre from '@dagrejs/dagre';
import type { Edge, Node } from '@xyflow/react';
import { isFaultState, type NormalizedTaskState, type WorkbenchTask } from './stageMap';

export const DAG_NODE_WIDTH = 236;
export const DAG_NODE_HEIGHT = 82;

export interface FoundryNodeData extends Record<string, unknown> {
  task: WorkbenchTask;
  selected: boolean;
  layer: number;
}

export type FoundryFlowNode = Node<FoundryNodeData, 'foundryTask'>;

export interface DagLayoutResult {
  nodes: FoundryFlowNode[];
  edges: Edge[];
  focusNodeId: string | null;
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
): DagLayoutResult {
  if (!tasks.length) {
    return { nodes: [], edges: [], focusNodeId: null };
  }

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
  for (const task of tasks) {
    taskMap.set(task.id, task);
    g.setNode(task.id, { width: DAG_NODE_WIDTH, height: DAG_NODE_HEIGHT });
  }

  const rawEdges: Array<{ source: string; target: string }> = [];
  const seenEdges = new Set<string>();
  for (const task of tasks) {
    for (const dep of task.dependencies) {
      if (!taskMap.has(dep) || dep === task.id) continue;
      const key = `${dep}->${task.id}`;
      if (seenEdges.has(key)) continue;
      seenEdges.add(key);
      g.setEdge(dep, task.id);
      rawEdges.push({ source: dep, target: task.id });
    }
  }

  dagre.layout(g);

  // Compute distinct sorted X ranks to assign 1-based visual layer numbers.
  const distinctXs = Array.from(
    new Set(
      tasks.map((t) => {
        const pos = g.node(t.id);
        return Math.round((pos?.x ?? 0) / 10) * 10;
      }),
    ),
  ).sort((a, b) => a - b);

  const nodes: FoundryFlowNode[] = tasks.map((task) => {
    const pos = g.node(task.id) ?? { x: DAG_NODE_WIDTH / 2, y: DAG_NODE_HEIGHT / 2 };
    const roundedX = Math.round(pos.x / 10) * 10;
    const layer = Math.max(1, distinctXs.indexOf(roundedX) + 1);
    return {
      id: task.id,
      type: 'foundryTask',
      position: {
        x: Math.round(pos.x - DAG_NODE_WIDTH / 2),
        y: Math.round(pos.y - DAG_NODE_HEIGHT / 2),
      },
      data: {
        task,
        selected: task.id === selectedTaskId,
        layer,
      },
    };
  });

  const edges: Edge[] = rawEdges.map(({ source, target }) => {
    const targetTask = taskMap.get(target);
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

  const focusNode =
    tasks.find((t) => isFaultState(t.state)) ??
    tasks.find((t) => t.state === 'running') ??
    tasks[tasks.length - 1] ??
    null;

  return {
    nodes,
    edges,
    focusNodeId: focusNode?.id ?? null,
  };
}
