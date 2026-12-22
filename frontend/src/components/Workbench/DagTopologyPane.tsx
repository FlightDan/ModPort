import {
  Background,
  Handle,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type NodeProps,
} from '@xyflow/react';
import { Crosshair, Minus, Plus, RotateCcw } from 'lucide-react';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  DAG_NODE_HEIGHT,
  DAG_NODE_WIDTH,
  buildDagLayout,
  type FoundryFlowNode,
} from '../../lib/dagLayout';
import { StatusMark, statusColor, taskSurface } from './StatusMark';
import { type WorkbenchTask } from '../../lib/stageMap';
import { cn } from '../ui/Primitives';

function FoundryTaskNode({ data }: NodeProps<FoundryFlowNode>) {
  const { t } = useTranslation();
  const { task, selected, reworkedHistory } = data;
  const isReworked = Boolean(task.reworked);
  const done = task.state === 'completed';
  const foldedCount = !isReworked ? (reworkedHistory?.length ?? 0) : 0;
  const statusText = isReworked
    ? t('status.reworked')
    : t(`status.${task.displayState ?? task.state}`, { defaultValue: task.state });

  return (
    <div
      style={{
        width: DAG_NODE_WIDTH,
        minHeight: foldedCount > 0 ? DAG_NODE_HEIGHT + 22 : DAG_NODE_HEIGHT,
      }}
      className={cn(
        'rounded-[6px] border px-3 py-2.5 text-left transition-colors duration-150 select-none',
        isReworked
          ? cn(
              'border-rule bg-bench/75 opacity-80',
              selected && 'ring-1 ring-rule-strong ring-offset-1 ring-offset-canvas',
            )
          : taskSurface(task.state, selected),
      )}
    >
      <Handle
        type="target"
        position={Position.Left}
        className="!h-2 !w-2 !border-rule !bg-rule-strong"
      />
      <div className="flex items-start justify-between gap-2">
        {isReworked ? (
          <RotateCcw aria-hidden className="mt-0.5 h-3.5 w-3.5 shrink-0 text-ink-muted" />
        ) : (
          <StatusMark state={task.state} />
        )}
        <span
          className={cn(
            'text-[12.5px] font-semibold flex-1 truncate',
            isReworked || done
              ? 'text-ink-secondary'
              : task.state === 'pending'
                ? 'text-ink-muted'
                : 'text-ink-primary',
          )}
        >
          {isReworked ? `${task.label}${t('workbench.reworkedParen')}` : task.label}
        </span>
        <span
          className={cn(
            'shrink-0 text-[11px] font-medium',
            isReworked ? 'text-ink-muted' : statusColor(task.state),
          )}
        >
          {statusText}
        </span>
      </div>
      <div className="mt-1.5 text-[11px] text-ink-muted truncate">
        {!isReworked && task.errorCode && <span className={statusColor(task.state)}>{task.errorCode} · </span>}
        {task.detail || task.stageId}
      </div>
      {foldedCount > 0 && (
        <div className="mt-1.5 flex items-center gap-1 border-t border-rule/70 pt-1 text-[10.5px] text-ink-muted">
          <RotateCcw aria-hidden className="h-3 w-3 shrink-0 text-patina" />
          <span className="truncate">{t('dag.foldedReworkedBadge', { count: foldedCount })}</span>
        </div>
      )}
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
  waiting: 'var(--boundary-brass)',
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
  const [showReworked, setShowReworked] = useState(false);

  const layout = useMemo(
    () => buildDagLayout(tasks, selectedTaskId, DAG_CSS_VAR_COLORS, { showReworked }),
    [tasks, selectedTaskId, showReworked],
  );

  const focusActiveNode = useCallback(() => {
    let targetId = layout.focusNodeId;
    if (layout.activeNodeIds.length > 1 && selectedTaskId) {
      const idx = layout.activeNodeIds.indexOf(selectedTaskId);
      if (idx >= 0) {
        targetId = layout.activeNodeIds[(idx + 1) % layout.activeNodeIds.length];
      }
    }
    if (targetId) {
      onSelectTask(targetId);
      void rf.fitView({ nodes: [{ id: targetId }], padding: 0.9, duration: 220, maxZoom: 1.15 });
    } else {
      void rf.fitView({ padding: 0.25, duration: 220 });
    }
  }, [layout.activeNodeIds, layout.focusNodeId, onSelectTask, rf, selectedTaskId]);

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
            <StatusMark state="completed" />
            {t('dag.legendDone')}
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-1.5 w-1.5 rounded-full bg-patina" />
            {t('dag.legendRunning')}
          </span>
          <span className="inline-flex items-center gap-1.5">
            <StatusMark state="blocked" />
            {t('dag.legendBlocked')}
          </span>
          <span className="inline-flex items-center gap-1.5">
            <StatusMark state="failed" />
            {t('status.failed')}
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-1.5 w-1.5 rounded-full border border-ink-muted" />
            {t('dag.legendPending')}
          </span>
        </div>

        <div className="flex items-center gap-1.5">
          {layout.reworkedCount > 0 && (
            <button
              type="button"
              data-testid="dag-toggle-reworked"
              onClick={() => setShowReworked((v) => !v)}
              className="foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[4px] border border-rule bg-bench px-2.5 text-[11.5px] text-ink-secondary hover:border-rule-strong hover:bg-elevated hover:text-ink-primary"
            >
              <RotateCcw className="h-3.5 w-3.5 text-patina shrink-0" />
              {showReworked
                ? t('dag.hideReworked', { count: layout.reworkedCount })
                : t('dag.showReworked', { count: layout.reworkedCount })}
            </button>
          )}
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
