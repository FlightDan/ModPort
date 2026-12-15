import {
  Background,
  Handle,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type NodeProps,
} from '@xyflow/react';
import { Crosshair, Minus, Plus } from 'lucide-react';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  DAG_NODE_HEIGHT,
  DAG_NODE_WIDTH,
  buildDagLayout,
  type FoundryFlowNode,
} from '../../lib/dagLayout';
import { isFaultState, type WorkbenchTask } from '../../lib/stageMap';
import { cn } from '../ui/Primitives';

function FoundryTaskNode({ data }: NodeProps<FoundryFlowNode>) {
  const { t } = useTranslation();
  const { task, selected } = data;
  const fault = isFaultState(task.state);
  const running = task.state === 'running';
  const done = task.state === 'completed';
  const statusText = t(`status.${task.state}`, { defaultValue: task.state });

  return (
    <div
      style={{ width: DAG_NODE_WIDTH, minHeight: DAG_NODE_HEIGHT }}
      className={cn(
        'rounded-[6px] border px-3 py-2.5 text-left transition-colors duration-150 select-none',
        fault
          ? selected
            ? 'border-oxide bg-oxide-tint ring-1 ring-oxide'
            : 'border-oxide-rule bg-oxide-tint'
          : running
            ? selected
              ? 'border-patina bg-patina-tint ring-1 ring-patina'
              : 'border-patina-rule bg-patina-tint'
            : selected
              ? 'border-patina bg-elevated'
              : 'border-rule bg-bench',
      )}
    >
      <Handle
        type="target"
        position={Position.Left}
        className="!h-2 !w-2 !border-rule !bg-rule-strong"
      />
      <div className="flex items-start justify-between gap-2">
        <span
          className={cn(
            'text-[12.5px] font-semibold truncate',
            done ? 'text-ink-secondary' : 'text-ink-primary',
          )}
        >
          {task.label}
        </span>
        <span
          className={cn(
            'shrink-0 text-[11px] font-medium',
            fault && 'text-oxide',
            running && 'text-patina',
            !fault && !running && 'text-ink-muted',
          )}
        >
          {statusText}
        </span>
      </div>
      <div className="mt-1.5 text-[11px] text-ink-muted truncate">
        {task.detail || task.stageId}
      </div>
      <Handle
        type="source"
        position={Position.Right}
        className="!h-2 !w-2 !border-rule !bg-rule-strong"
      />
    </div>
  );
}

const DAG_CSS_VAR_COLORS = {
  running: 'var(--accent-patina)',
  fault: 'var(--signal-oxide)',
  defaultEdge: 'var(--border-strong)',
};

const NODE_TYPES = {
  foundryTask: FoundryTaskNode,
};

function DagCanvasInner({
  tasks,
  selectedTaskId,
  onSelectTask,
}: {
  tasks: WorkbenchTask[];
  selectedTaskId: string | null;
  onSelectTask: (taskId: string) => void;
}) {
  const { t } = useTranslation();
  const rf = useReactFlow();
  const [zoomPct, setZoomPct] = useState(100);

  const layout = useMemo(
    () => buildDagLayout(tasks, selectedTaskId, DAG_CSS_VAR_COLORS),
    [tasks, selectedTaskId],
  );

  const focusActiveNode = useCallback(() => {
    const targetId = layout.focusNodeId;
    if (targetId) {
      onSelectTask(targetId);
      void rf.fitView({ nodes: [{ id: targetId }], padding: 0.9, duration: 220, maxZoom: 1.15 });
    } else {
      void rf.fitView({ padding: 0.25, duration: 220 });
    }
  }, [layout.focusNodeId, onSelectTask, rf]);

  useEffect(() => {
    if (layout.nodes.length > 0) {
      const id = window.setTimeout(() => {
        void rf.fitView({ padding: 0.25, duration: 180, maxZoom: 1.05 });
      }, 40);
      return () => window.clearTimeout(id);
    }
    return undefined;
  }, [layout.nodes.length, rf]);

  if (tasks.length === 0) {
    return (
      <div className="flex flex-1 items-center justify-center p-8 text-[12.5px] text-ink-muted">
        {t('dag.empty')}
      </div>
    );
  }

  return (
    <div className="flex flex-1 flex-col min-w-0 min-h-0">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-rule px-4 py-2 text-[11.5px] shrink-0">
        <div className="flex flex-wrap items-center gap-3.5 text-ink-secondary">
          <span className="inline-flex items-center gap-1.5">
            <span className="h-1.5 w-1.5 rounded-full bg-ink-done" />
            {t('dag.legendDone')}
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-1.5 w-1.5 rounded-full bg-patina" />
            {t('dag.legendRunning')}
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-1.5 w-1.5 rounded-full bg-oxide" />
            {t('dag.legendBlocked')}
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-1.5 w-1.5 rounded-full border border-ink-muted" />
            {t('dag.legendPending')}
          </span>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={focusActiveNode}
            className="foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[4px] border border-rule bg-bench px-2.5 text-[11.5px] text-ink-primary hover:border-rule-strong hover:bg-elevated"
          >
            <Crosshair className="h-3.5 w-3.5 text-patina" />
            {t('dag.focusActive')}
          </button>
          <div className="inline-flex items-center rounded-[4px] border border-rule bg-bench">
            <button
              type="button"
              aria-label={t('dag.zoomOut')}
              onClick={() => void rf.zoomOut({ duration: 140 })}
              className="inline-flex h-7 w-7 items-center justify-center text-ink-secondary hover:text-ink-primary"
            >
              <Minus className="h-3 w-3" />
            </button>
            <button
              type="button"
              onClick={() => void rf.fitView({ padding: 0.25, duration: 180 })}
              className="h-7 border-x border-rule px-2 font-mono text-[11px] text-ink-secondary hover:text-ink-primary tabular-nums"
              title={t('dag.fitAll')}
            >
              {zoomPct}%
            </button>
            <button
              type="button"
              aria-label={t('dag.zoomIn')}
              onClick={() => void rf.zoomIn({ duration: 140 })}
              className="inline-flex h-7 w-7 items-center justify-center text-ink-secondary hover:text-ink-primary"
            >
              <Plus className="h-3 w-3" />
            </button>
          </div>
        </div>
      </div>

      <div className="flex-1 min-h-[280px] relative">
        <ReactFlow
          nodes={layout.nodes}
          edges={layout.edges}
          nodeTypes={NODE_TYPES}
          onNodeClick={(_ev, node) => onSelectTask(node.id)}
          onMoveEnd={(_ev, vp) => setZoomPct(Math.round(vp.zoom * 100))}
          minZoom={0.35}
          maxZoom={1.75}
          nodesDraggable={false}
          nodesConnectable={false}
          proOptions={{ hideAttribution: true }}
        >
          <Background color="var(--border-rule)" gap={28} size={1} />
        </ReactFlow>
      </div>

      <div className="border-t border-rule bg-rail/70 px-4 py-2 text-[11.5px] text-ink-muted shrink-0">
        {t('dag.footerHint')}
      </div>
    </div>
  );
}

export function DagTopologyPane(props: {
  tasks: WorkbenchTask[];
  selectedTaskId: string | null;
  onSelectTask: (taskId: string) => void;
}) {
  return (
    <ReactFlowProvider>
      <DagCanvasInner {...props} />
    </ReactFlowProvider>
  );
}
