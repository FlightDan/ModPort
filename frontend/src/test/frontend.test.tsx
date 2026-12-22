import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import App from '../App';
import { api } from '../api/client';
import { getBridge } from '../api/transport';
import type {
  BillingSettings,
  BootstrapResponse,
  Capabilities,
  JavaInstallStatus,
  ModelConfig,
  ModelSettingsResponse,
  PreferencesSettings,
  ProviderSpec,
  RemoteMonitorStatus,
  RunDetail,
  UpdateStatus,
} from '../api/types';
import { DeliveryView } from '../components/Delivery/DeliveryView';
import { LaunchpadView } from '../components/Launchpad/LaunchpadView';
import { ReworkModal, StageOverridesModal, WikiModal } from '../components/Modals/AllModals';
import { BillingTab } from '../components/Settings/BillingTab';
import { EnvironmentTab } from '../components/Settings/EnvironmentTab';
import { ProvidersTab } from '../components/Settings/ProvidersTab';
import { RolesTab } from '../components/Settings/RolesTab';
import { SettingsView } from '../components/Settings/SettingsView';
import { SidebarRail } from '../components/Shell/SidebarRail';
import {
  SupervisorView,
  clearChatAttachmentPreviewCache,
  seedChatAttachmentPreview,
  type PendingChatImage,
} from '../components/Supervisor/SupervisorView';
import { StatusMark, toneFor } from '../components/Workbench/StatusMark';
import { DagTopologyPane } from '../components/Workbench/DagTopologyPane';
import { TaskListPane } from '../components/Workbench/TaskListPane';
import { WorkbenchView } from '../components/Workbench/WorkbenchView';
import '../i18n';
import enLocale from '../i18n/locales/en.json';
import zhLocale from '../i18n/locales/zh-CN.json';
import { buildDagLayout } from '../lib/dagLayout';
import { createInitialLaunchpadDraft } from '../lib/draftStore';
import {
  findActiveFallback,
  findInvalidModelRefs,
  reconcileModelConfig,
} from '../lib/modelSettings';
import {
  estimateRunCost,
  estimateUsageSummaryCost,
  formatBytes,
  formatContextThreshold,
  formatDuration,
  formatMoney,
  formatTokens,
  isUtcTimeInOffPeak,
  resolvePriceForContext,
  safeContributionUrl,
} from '../lib/format';
import { loadSelfCheckState, toggleSelfCheckItem } from '../lib/selfCheck';
import { computePhaseStates, markReworkedTasks, type WorkbenchTask } from '../lib/stageMap';

function flattenKeys(obj: Record<string, unknown>, prefix = ''): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(obj)) {
    const key = prefix ? `${prefix}.${k}` : k;
    if (v && typeof v === 'object' && !Array.isArray(v)) {
      Object.assign(out, flattenKeys(v as Record<string, unknown>, key));
    } else if (typeof v === 'string') {
      out[key] = v;
    }
  }
  return out;
}

function placeholdersOf(text: string): string[] {
  return Array.from(text.matchAll(/\{\{(\w+)\}\}/g), (m) => m[1]).sort();
}

describe('i18n locale parity', () => {
  it('maintains 100% identical keys and interpolation placeholders across zh-CN and en', () => {
    const zh = flattenKeys(zhLocale as Record<string, unknown>);
    const en = flattenKeys(enLocale as Record<string, unknown>);
    expect(Object.keys(en).sort()).toEqual(Object.keys(zh).sort());
    for (const key of Object.keys(zh)) {
      expect(placeholdersOf(en[key]), `placeholder mismatch for ${key}`).toEqual(
        placeholdersOf(zh[key]),
      );
    }
  });
});

describe('formatters and cost estimation', () => {
  it('formats tokens, durations, bytes, and currency cleanly', () => {
    expect(formatTokens(924500)).toBe('924.5k');
    expect(formatTokens(1840000)).toBe('1.84M');
    expect(formatTokens(420)).toBe('420');
    expect(formatDuration(814)).toBe('00:13:34');
    expect(formatBytes(6_427_771)).toBe('6.13 MB');
    expect(formatMoney(1.5, 'USD')).toBe('$1.50');
    expect(formatMoney(2.0, 'CNY')).toBe('¥14.50');
  });

  it('estimates run and 7-day usage cost accurately with cache savings', () => {
    const billing = {
      currency: 'USD' as const,
      soft_alert_usd: 15,
      default_max_hours: 4,
      default_max_tokens: 5_000_000,
      prices: {
        'openai/gpt-5.4': { input: 2.5, cache_read: 0.25, cache_write: 2.5, output: 15.0 },
      },
    };
    const runEst = estimateRunCost(
      {
        id: 'desktop-1',
        status: 'running',
        model_policy: {
          default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
          roles: {},
          stages: {},
        },
        budget: {
          token_breakdown: {
            input_tokens: 1_000_000,
            cache_read_input_tokens: 1_000_000,
            cache_creation_input_tokens: 0,
            output_tokens: 100_000,
            breakdown_complete: true,
          },
        },
      },
      billing,
    );
    expect(runEst.totalUsd).toBeCloseTo(2.5 + 0.25 + 1.5, 4);
    expect(runEst.cacheSavedUsd).toBeCloseTo(2.25, 4);

    const ledgerEst = estimateUsageSummaryCost(
      {
        days: 7,
        total_tokens: 2_100_000,
        input_tokens: 1_000_000,
        cache_read_input_tokens: 1_000_000,
        cache_creation_input_tokens: 0,
        total_input_tokens: 2_000_000,
        output_tokens: 100_000,
        reasoning_tokens: 0,
        runs_counted: 2,
        runs_incomplete: 0,
        by_model: {
          'openai/gpt-5.4': {
            input_tokens: 1_000_000,
            cache_read_input_tokens: 1_000_000,
            cache_creation_input_tokens: 0,
            output_tokens: 100_000,
            total_tokens: 2_100_000,
          },
        },
      },
      billing,
    );
    expect(ledgerEst.totalUsd).toBeCloseTo(4.25, 4);
    expect(ledgerEst.cacheSavedUsd).toBeCloseTo(2.25, 4);
  });

  it('resolves context-tiered pricing accurately per turn context without confusing multi-turn totals', () => {
    expect(formatContextThreshold(32_000)).toBe('32k');
    expect(formatContextThreshold(272_000)).toBe('272k');
    expect(formatContextThreshold(1_000_000)).toBe('1M');
    expect(formatContextThreshold(131_072)).toBe('131,072');

    const tieredPrice = {
      input: 2.5,
      cache_read: 0.25,
      cache_write: 2.5,
      output: 15.0,
      tiers: [
        { min_context_tokens: 272_000, input: 5.0, cache_read: 0.5, cache_write: 5.0, output: 22.5 },
      ],
    };
    expect(resolvePriceForContext(tieredPrice, 100_000).input).toBe(2.5);
    expect(resolvePriceForContext(tieredPrice, 272_000).input).toBe(2.5);
    expect(resolvePriceForContext(tieredPrice, 272_001).input).toBe(5.0);

    const billing: BillingSettings = {
      currency: 'USD',
      soft_alert_usd: 15,
      default_max_hours: 4,
      default_max_tokens: 5_000_000,
      prices: { 'openai/gpt-5.4': tieredPrice },
    };

    const lowCtxRun = estimateRunCost(
      {
        id: 'run-low',
        status: 'running',
        model_policy: {
          default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
          roles: {},
          stages: {},
        },
        budget: {
          token_breakdown: {
            input_tokens: 1_000_000,
            cache_read_input_tokens: 1_000_000,
            cache_creation_input_tokens: 0,
            total_input_tokens: 2_000_000,
            output_tokens: 100_000,
            model_turns: 20,
            breakdown_complete: true,
          },
        },
      },
      billing,
    );
    expect(lowCtxRun.totalUsd).toBeCloseTo(2.5 + 0.25 + 1.5, 4);

    const highCtxRun = estimateRunCost(
      {
        id: 'run-high',
        status: 'running',
        model_policy: {
          default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
          roles: {},
          stages: {},
        },
        budget: {
          token_breakdown: {
            input_tokens: 1_000_000,
            cache_read_input_tokens: 1_000_000,
            cache_creation_input_tokens: 0,
            total_input_tokens: 2_000_000,
            output_tokens: 100_000,
            model_turns: 5,
            breakdown_complete: true,
          },
        },
      },
      billing,
    );
    expect(highCtxRun.totalUsd).toBeCloseTo(5.0 + 0.5 + 2.25, 4);
    expect(highCtxRun.cacheSavedUsd).toBeCloseTo(4.5, 4);

    const highCtxLedger = estimateUsageSummaryCost(
      {
        days: 7,
        total_tokens: 2_100_000,
        input_tokens: 1_000_000,
        cache_read_input_tokens: 1_000_000,
        cache_creation_input_tokens: 0,
        total_input_tokens: 2_000_000,
        output_tokens: 100_000,
        reasoning_tokens: 0,
        runs_counted: 1,
        runs_incomplete: 0,
        by_model: {
          'openai/gpt-5.4': {
            input_tokens: 1_000_000,
            cache_read_input_tokens: 1_000_000,
            cache_creation_input_tokens: 0,
            output_tokens: 100_000,
            total_tokens: 2_100_000,
            model_turns: 5,
          },
        },
      },
      billing,
    );
    expect(highCtxLedger.totalUsd).toBeCloseTo(7.75, 4);
  });

  it('matches UTC off-peak windows across same-day, midnight-end, cross-midnight, and weekend schedules', () => {
    const utcSec = (iso: string) => Math.floor(Date.parse(iso) / 1000);

    // 14:00-00:00 UTC weekdays only (ends at midnight, does NOT spill into Saturday 00:00)
    const weekdayEve = [{ start_utc: '14:00', end_utc: '00:00', weekdays: [1, 2, 3, 4, 5] }];
    expect(isUtcTimeInOffPeak(weekdayEve, utcSec('2026-12-18T13:59:00Z'))).toBe(false); // Fri 13:59
    expect(isUtcTimeInOffPeak(weekdayEve, utcSec('2026-12-18T14:00:00Z'))).toBe(true);  // Fri 14:00
    expect(isUtcTimeInOffPeak(weekdayEve, utcSec('2026-12-18T23:59:00Z'))).toBe(true);  // Fri 23:59
    expect(isUtcTimeInOffPeak(weekdayEve, utcSec('2026-12-19T00:00:00Z'))).toBe(false); // Sat 00:00

    // 15:00-01:00 UTC crossing midnight on weekdays -> covers Sat 00:30, stops at Sat 01:00
    const crossMidnight = [{ start_utc: '15:00', end_utc: '01:00', weekdays: [1, 2, 3, 4, 5] }];
    expect(isUtcTimeInOffPeak(crossMidnight, utcSec('2026-12-18T15:00:00Z'))).toBe(true);  // Fri 15:00
    expect(isUtcTimeInOffPeak(crossMidnight, utcSec('2026-12-19T00:30:00Z'))).toBe(true);  // Sat 00:30
    expect(isUtcTimeInOffPeak(crossMidnight, utcSec('2026-12-19T01:00:00Z'))).toBe(false); // Sat 01:00

    // Weekend all-day (00:00-00:00 Sat/Sun)
    const weekendAllDay = [{ start_utc: '00:00', end_utc: '00:00', weekdays: [6, 7] }];
    expect(isUtcTimeInOffPeak(weekendAllDay, utcSec('2026-12-19T12:00:00Z'))).toBe(true);  // Sat noon
    expect(isUtcTimeInOffPeak(weekendAllDay, utcSec('2026-12-21T00:00:00Z'))).toBe(false); // Mon 00:00

    const billing: BillingSettings = {
      currency: 'USD',
      soft_alert_usd: 15,
      default_max_hours: 4,
      default_max_tokens: 5_000_000,
      prices: {
        'deepseek/deepseek-v4-flash': {
          input: 0.3,
          cache_read: 0.006,
          cache_write: 0.0,
          output: 1.2,
          off_peak: {
            windows: [{ start_utc: '14:00', end_utc: '00:00', weekdays: [1, 2, 3, 4, 5, 6, 7] }],
            input: 0.15,
            cache_read: 0.003,
            cache_write: 0.0,
            output: 0.6,
          },
        },
      },
    };

    // Per-run ledger pricing uses each run's UTC timestamp (1 peak run + 1 off-peak run)
    const mixedLedger = estimateUsageSummaryCost(
      {
        days: 7,
        total_tokens: 4_000_000,
        input_tokens: 2_000_000,
        cache_read_input_tokens: 0,
        cache_creation_input_tokens: 0,
        total_input_tokens: 2_000_000,
        output_tokens: 2_000_000,
        reasoning_tokens: 0,
        runs_counted: 2,
        runs_incomplete: 0,
        by_model: {},
        by_run: [
          {
            model: 'deepseek/deepseek-v4-flash',
            created_at: utcSec('2026-12-18T03:00:00Z'), // Peak: 0.3 + 1.2 = 1.5
            input_tokens: 1_000_000,
            cache_read_input_tokens: 0,
            cache_creation_input_tokens: 0,
            output_tokens: 1_000_000,
            total_tokens: 2_000_000,
            model_turns: 4,
          },
          {
            model: 'deepseek/deepseek-v4-flash',
            created_at: utcSec('2026-12-18T16:00:00Z'), // Off-peak: 0.15 + 0.6 = 0.75
            input_tokens: 1_000_000,
            cache_read_input_tokens: 0,
            cache_creation_input_tokens: 0,
            output_tokens: 1_000_000,
            total_tokens: 2_000_000,
            model_turns: 4,
          },
        ],
      },
      billing,
    );
    expect(mixedLedger.totalUsd).toBeCloseTo(2.25, 4);
  });

  it('enforces strict GitHub allowlist on contribution URLs', () => {
    expect(safeContributionUrl('https://github.com/login/device')).toBe('https://github.com/login/device');
    expect(safeContributionUrl('https://github.com/FlightDan/modport-wiki-for-agents/pull/42')).toBe(
      'https://github.com/FlightDan/modport-wiki-for-agents/pull/42',
    );
    expect(safeContributionUrl('https://evil.example/FlightDan/modport-wiki-for-agents/pull/42')).toBeNull();
    expect(safeContributionUrl('javascript:alert(1)')).toBeNull();
  });
});

describe('DAG layout and local self-check persistence', () => {
  it('computes LR layered positions, colors active/blocked edges, and focuses fault node first', () => {
    const tasks: WorkbenchTask[] = [
      {
        id: 'env_prepare',
        stageId: 'env_prepare',
        phase: 'preparation',
        label: 'Env Prepare',
        objective: null,
        state: 'completed',
        detail: 'JDK 25 ready',
        errorCode: null,
        attempts: 1,
        activeAgents: 0,
        dependencies: [],
        paths: [],
        artifacts: [],
        updatedAt: 10,
      },
      {
        id: 'task-mixin',
        stageId: 'coder',
        phase: 'coding',
        label: 'PlayerAttackMixin',
        objective: null,
        state: 'failed',
        detail: 'signature mismatch',
        errorCode: 'mixin_target_mismatch',
        attempts: 2,
        activeAgents: 0,
        dependencies: ['env_prepare'],
        paths: [],
        artifacts: [],
        updatedAt: 20,
      },
      {
        id: 'task-tracks',
        stageId: 'coder',
        phase: 'coding',
        label: 'TrackBlockEntity',
        objective: null,
        state: 'running',
        detail: 'migrating ValueInput',
        errorCode: null,
        attempts: 1,
        activeAgents: 1,
        dependencies: ['env_prepare'],
        paths: [],
        artifacts: [],
        updatedAt: 21,
      },
    ];

    const layout = buildDagLayout(tasks, 'task-mixin');
    expect(layout.nodes).toHaveLength(3);
    expect(layout.edges).toHaveLength(2);
    expect(layout.focusNodeId).toBe('task-tracks');
    expect(layout.activeNodeIds).toEqual(['task-tracks']);

    const faultOnlyTasks = tasks.map((t) =>
      t.id === 'task-tracks' ? { ...t, state: 'completed' as const } : t,
    );
    const faultOnlyLayout = buildDagLayout(faultOnlyTasks, null);
    expect(faultOnlyLayout.focusNodeId).toBe('task-mixin');
    expect(faultOnlyLayout.activeNodeIds).toEqual(['task-mixin']);

    const envNode = layout.nodes.find((n) => n.id === 'env_prepare')!;
    const mixinNode = layout.nodes.find((n) => n.id === 'task-mixin')!;
    expect(mixinNode.position.x).toBeGreaterThan(envNode.position.x);
    expect(mixinNode.data.layer).toBe(2);

    const faultEdge = layout.edges.find((e) => e.target === 'task-mixin')!;
    const runEdge = layout.edges.find((e) => e.target === 'task-tracks')!;
    expect(faultEdge.style?.stroke).toBe('#c95c57');
    expect(runEdge.style?.stroke).toBe('#4ba391');
    expect(runEdge.animated).toBe(true);
  });

  it('auto-folds reworked probe_adapter attempts in stage status, DAG layout, DagTopologyPane, and TaskListPane', () => {
    const mkAttempt = (
      attempt: number,
      state: WorkbenchTask['state'],
    ): WorkbenchTask => ({
      id: `probe_adapter.e0_a${attempt}`,
      stageId: 'probe_adapter',
      phase: 'preparation',
      label: `probe_adapter.e0_a${attempt}`,
      objective: null,
      state,
      detail: state === 'failed' ? 'missing_probe_artifact' : 'probe_adapter',
      errorCode: null,
      attempts: 1,
      activeAgents: state === 'running' ? 1 : 0,
      dependencies: ['probe_prepare'],
      paths: [],
      artifacts: [],
      updatedAt: attempt,
    });

    const tasks: WorkbenchTask[] = [
      {
        id: 'probe_prepare',
        stageId: 'probe_prepare',
        phase: 'preparation',
        label: 'probe_prepare',
        objective: null,
        state: 'completed',
        detail: 'probe_prepare',
        errorCode: null,
        attempts: 1,
        activeAgents: 0,
        dependencies: [],
        paths: [],
        artifacts: [],
        updatedAt: 0,
      },
      mkAttempt(1, 'failed'),
      mkAttempt(2, 'failed'),
      mkAttempt(3, 'failed'),
      mkAttempt(4, 'failed'),
      mkAttempt(5, 'failed'),
      mkAttempt(6, 'running'),
    ];

    const annotated = markReworkedTasks(tasks);
    expect(annotated.filter((t) => t.reworked).map((t) => t.id)).toEqual([
      'probe_adapter.e0_a1',
      'probe_adapter.e0_a2',
      'probe_adapter.e0_a3',
      'probe_adapter.e0_a4',
      'probe_adapter.e0_a5',
    ]);
    expect(annotated.find((t) => t.id === 'probe_adapter.e0_a6')?.reworked).toBe(false);

    const run: RunDetail = { id: 'run-probe', status: 'running', state: 'running' };
    expect(computePhaseStates(run, annotated).preparation).toBe('running');

    const folded = buildDagLayout(tasks, null);
    expect(folded.reworkedCount).toBe(5);
    expect(folded.nodes.map((n) => n.id).sort()).toEqual(['probe_adapter.e0_a6', 'probe_prepare']);
    expect(folded.focusNodeId).toBe('probe_adapter.e0_a6');
    expect(folded.activeNodeIds).toEqual(['probe_adapter.e0_a6']);
    const e0a6Node = folded.nodes.find((n) => n.id === 'probe_adapter.e0_a6')!;
    expect(e0a6Node.data.reworkedHistory).toHaveLength(5);

    const expanded = buildDagLayout(tasks, null, undefined, { showReworked: true });
    expect(expanded.nodes).toHaveLength(7);
    expect(expanded.focusNodeId).toBe('probe_adapter.e0_a6');

    const prevRO = globalThis.ResizeObserver;
    class ResizeObserverStub {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    globalThis.ResizeObserver = ResizeObserverStub as unknown as typeof ResizeObserver;
    try {
      const onSelectTask = vi.fn();
      const { unmount: unmountDag } = render(
        <DagTopologyPane tasks={tasks} selectedTaskId={null} onSelectTask={onSelectTask} />,
      );
      expect(screen.getByText('已折叠 5 次历史尝试（已返工 · 流程正常）')).toBeInTheDocument();
      expect(screen.queryByText(/probe_adapter\.e0_a1（已返工）/)).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: '定位活跃' }));
      expect(onSelectTask).toHaveBeenCalledWith('probe_adapter.e0_a6');

      const toggleBtn = screen.getByTestId('dag-toggle-reworked');
      fireEvent.click(toggleBtn);
      expect(screen.getByText('probe_adapter.e0_a1（已返工）')).toBeInTheDocument();
      fireEvent.click(toggleBtn);
      expect(screen.queryByText('probe_adapter.e0_a1（已返工）')).not.toBeInTheDocument();
      unmountDag();

      const onSelectList = vi.fn();
      render(
        <TaskListPane
          run={run}
          billing={null}
          activePhase="preparation"
          tasks={tasks}
          selectedTaskId={null}
          onSelectTask={onSelectList}
        />,
      );
      expect(screen.queryByText('5 失败')).not.toBeInTheDocument();
      expect(screen.getByText('5 已返工')).toBeInTheDocument();
      expect(screen.getByText('已自动开启新尝试继续推进，流程正常没坏，无需人工处理')).toBeInTheDocument();
      const group = screen.getByTestId('tasklist-reworked-group');
      const groupToggle = within(group).getByRole('button', { name: /历史尝试（已返工 · 5 项）/ });
      expect(groupToggle).toHaveAttribute('aria-expanded', 'false');
      fireEvent.click(groupToggle);
      expect(groupToggle).toHaveAttribute('aria-expanded', 'true');
      expect(within(group).getByText('probe_adapter.e0_a1（已返工）')).toBeInTheDocument();
    } finally {
      globalThis.ResizeObserver = prevRO;
      cleanup();
    }
  });

  it('stores local self-check toggles isolated per runId', () => {
    window.localStorage.clear();
    expect(loadSelfCheckState('run-a')).toEqual({});
    const next = toggleSelfCheckItem('run-a', 'custom_gameplay_semantics');
    expect(next.custom_gameplay_semantics).toBe(true);
    expect(loadSelfCheckState('run-a').custom_gameplay_semantics).toBe(true);
    expect(loadSelfCheckState('run-b')).toEqual({});
  });
});

describe('EnvironmentTab Java install options and reuse display', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  const baseCaps: Capabilities = {
    create_run: true,
    rework_run: true,
    cancel_run: true,
    chat_supervisor: true,
    configure_providers: true,
    configure_roles: true,
    configure_billing: true,
    configure_environment: true,
    local_folder_picker: true,
    open_workspace: true,
    open_artifacts: true,
    open_data_dir: true,
    wiki_contribute: true,
    remote_monitor_control: true,
    app_updates: true,
  };

  const basePrefs: PreferencesSettings = {
    max_parallel_coders: 3,
    default_workspace_mode: 'git_worktree',
    watchdog_enabled: true,
    remote_monitor_host: '127.0.0.1',
    remote_monitor_port: 8740,
  };

  const baseRemote: RemoteMonitorStatus = {
    enabled: false,
    host: '127.0.0.1',
    port: 8740,
    url: null,
    token: null,
  };

  const baseUpdate: UpdateStatus = {
    status: 'idle',
    currentVersion: '2.0.0',
    latestVersion: null,
    releaseUrl: null,
    checkedAt: null,
    errorCode: null,
  };

  function makeBootstrap(javaReady: boolean): BootstrapResponse {
    return {
      mode: 'desktop',
      auth_state: 'authenticated',
      capabilities: baseCaps,
      app_version: '2.0.0',
      workflow_version: 1,
      platform: 'Linux',
      data_root: '/tmp/modport',
      environment: {
        ready: javaReady,
        checks: [
          javaReady
            ? {
                id: 'java',
                label: 'Java',
                ready: true,
                detail: '/tmp/modport/toolchains/jdks/temurin-21 · Java 21 (ModPort)',
              }
            : {
                id: 'java',
                label: 'Java',
                ready: false,
                detail: '安装迁移版本需要的 JDK；具体版本在实例环境准备中解析。',
                action: 'install_java_modport',
                action_label: '安装到 ModPort 目录（推荐）',
                secondary_action: 'install_java_global',
                secondary_action_label: '安装到全局',
              },
        ],
      },
      recent_runs: [],
    };
  }

  it('offers ModPort (recommended), Global, mirror selection, and Local JDK actions, and hides install buttons when ready', async () => {
    const startJavaSpy = vi.spyOn(api, 'startJavaInstall').mockResolvedValue({
      started: true,
      message: '已开始在后台安装 JDK 21。',
      java_install: {
        active: false,
        state: 'succeeded',
        stage: 'succeeded',
        scope: 'modport',
        mirror_preference: 'auto',
        mirror_id: 'tuna',
        source_host: 'mirrors.tuna.tsinghua.edu.cn',
        fallback_used: false,
        attempt: 1,
        total_attempts: 2,
        downloaded_bytes: 0,
        total_bytes: null,
        percent: 100,
        speed_bps: null,
        eta_seconds: null,
        elapsed_seconds: 1.2,
        extracted_entries: 0,
        total_entries: null,
        stalled: false,
        message: 'Java 21 已安装到 ModPort 目录',
        error: null,
        error_stage: null,
        started_at: 100,
        updated_at: 101,
        finished_at: 101,
      },
      environment: { ready: true, checks: [] },
    });
    const selectJavaSpy = vi.spyOn(getBridge(), 'selectJavaDirectory').mockResolvedValue({
      cancelled: false,
      java_home: '/opt/jdk-21',
      major: 21,
      detail: '/opt/jdk-21 · Java 21 (自定义)',
      message: '已绑定本地 JDK：/opt/jdk-21 · Java 21 (自定义)',
      environment: { ready: true, checks: [] },
    });
    const clearCustomSpy = vi.spyOn(api, 'clearCustomJava').mockResolvedValue({
      message: '已清除自定义 JDK 配置，恢复自动检测。',
      environment: { ready: false, checks: [] },
    });
    const onRefresh = vi.fn().mockResolvedValue(undefined);
    const onNotify = vi.fn();

    const { rerender } = render(
      <EnvironmentTab
        bootstrap={makeBootstrap(false)}
        capabilities={baseCaps}
        preferences={basePrefs}
        remoteMonitor={baseRemote}
        updateStatus={baseUpdate}
        locale="zh-CN"
        onChangePreferences={() => {}}
        onChangeRemoteMonitor={() => {}}
        onRefreshBootstrap={onRefresh}
        onSetLocale={() => {}}
        onCheckUpdates={async () => {}}
        onNotify={onNotify}
      />,
    );

    const modportBtn = screen.getByRole('button', { name: '安装到 ModPort 目录（推荐）' });
    const globalBtn = screen.getByRole('button', { name: '安装到全局' });
    const localBtn = screen.getByRole('button', { name: '选择已有 JDK 目录…' });
    const mirrorSelect = screen.getByLabelText('下载源');
    expect(modportBtn).toBeInTheDocument();
    expect(globalBtn).toBeInTheDocument();
    expect(localBtn).toBeInTheDocument();
    expect(mirrorSelect).toHaveValue('auto');

    fireEvent.click(modportBtn);
    await waitFor(() => {
      expect(startJavaSpy).toHaveBeenCalledWith({
        scope: 'modport',
        mirror: 'auto',
        replace_active: false,
      });
    });
    expect(onRefresh).toHaveBeenCalledTimes(1);

    fireEvent.change(mirrorSelect, { target: { value: 'tuna' } });
    fireEvent.click(screen.getByRole('button', { name: '安装到全局' }));
    await waitFor(() => {
      expect(startJavaSpy).toHaveBeenCalledWith({
        scope: 'global',
        mirror: 'tuna',
        replace_active: false,
      });
    });
    expect(onRefresh).toHaveBeenCalledTimes(2);

    fireEvent.click(localBtn);
    await waitFor(() => {
      expect(selectJavaSpy).toHaveBeenCalledTimes(1);
    });
    expect(onRefresh).toHaveBeenCalledTimes(3);

    const customBootstrap: BootstrapResponse = {
      ...makeBootstrap(true),
      environment: {
        ready: true,
        checks: [
          {
            id: 'java',
            label: 'Java',
            ready: true,
            source: 'custom',
            detail: '/opt/jdk-21 · Java 21 (自定义)',
          },
        ],
      },
    };

    rerender(
      <EnvironmentTab
        bootstrap={customBootstrap}
        capabilities={baseCaps}
        preferences={basePrefs}
        remoteMonitor={baseRemote}
        updateStatus={baseUpdate}
        locale="zh-CN"
        onChangePreferences={() => {}}
        onChangeRemoteMonitor={() => {}}
        onRefreshBootstrap={onRefresh}
        onSetLocale={() => {}}
        onCheckUpdates={async () => {}}
        onNotify={onNotify}
      />,
    );

    expect(screen.queryByRole('button', { name: '安装到 ModPort 目录（推荐）' })).toBeNull();
    expect(screen.queryByRole('button', { name: '安装到全局' })).toBeNull();
    expect(screen.getByText('/opt/jdk-21 · Java 21 (自定义)')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '恢复自动检测' }));
    await waitFor(() => {
      expect(clearCustomSpy).toHaveBeenCalledTimes(1);
    });
  });

  it('allows changing and resetting the separate instances directory via native folder picker', async () => {
    const selectInstancesSpy = vi.spyOn(getBridge(), 'selectInstancesDirectory').mockResolvedValue({
      cancelled: false,
      instances_dir: '/mnt/short-mp',
      source: 'custom',
      detail: '/mnt/short-mp (自定义)',
      message: '已切换独立实例目录（新建迁移项目将保存在此目录）：/mnt/short-mp',
      environment: { ready: true, checks: [] },
    });
    const clearInstancesSpy = vi.spyOn(api, 'clearCustomInstances').mockResolvedValue({
      message: '已恢复默认独立实例目录',
      environment: { ready: true, checks: [] },
    });
    const onRefresh = vi.fn().mockResolvedValue(undefined);
    const onNotify = vi.fn();

    const wsBootstrap: BootstrapResponse = {
      ...makeBootstrap(true),
      environment: {
        ready: true,
        checks: [
          {
            id: 'workspace',
            label: '独立实例目录',
            ready: true,
            detail: '/tmp/modport/instances',
            source: 'default',
            action: 'prepare_workspace',
            action_label: '准备工作目录',
          },
        ],
      },
    };

    const { rerender } = render(
      <EnvironmentTab
        bootstrap={wsBootstrap}
        capabilities={baseCaps}
        preferences={basePrefs}
        remoteMonitor={baseRemote}
        updateStatus={baseUpdate}
        locale="zh-CN"
        onChangePreferences={() => {}}
        onChangeRemoteMonitor={() => {}}
        onRefreshBootstrap={onRefresh}
        onSetLocale={() => {}}
        onCheckUpdates={async () => {}}
        onNotify={onNotify}
      />,
    );

    expect(screen.queryByRole('button', { name: '准备工作目录' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '更改实例目录' }));
    await waitFor(() => {
      expect(selectInstancesSpy).toHaveBeenCalledTimes(1);
      expect(onRefresh).toHaveBeenCalledTimes(1);
    });

    const customWsBootstrap: BootstrapResponse = {
      ...wsBootstrap,
      environment: {
        ready: true,
        checks: [
          {
            id: 'workspace',
            label: '独立实例目录',
            ready: true,
            detail: '/mnt/short-mp (自定义)',
            source: 'custom',
            action: 'prepare_workspace',
            action_label: '准备工作目录',
          },
        ],
      },
    };

    rerender(
      <EnvironmentTab
        bootstrap={customWsBootstrap}
        capabilities={baseCaps}
        preferences={basePrefs}
        remoteMonitor={baseRemote}
        updateStatus={baseUpdate}
        locale="zh-CN"
        onChangePreferences={() => {}}
        onChangeRemoteMonitor={() => {}}
        onRefreshBootstrap={onRefresh}
        onSetLocale={() => {}}
        onCheckUpdates={async () => {}}
        onNotify={onNotify}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '恢复默认目录' }));
    await waitFor(() => {
      expect(clearInstancesSpy).toHaveBeenCalledTimes(1);
    });
  });

  it('stacks Java setup actions and mirror selector cleanly without squeezing detail text', () => {
    render(
      <EnvironmentTab
        bootstrap={makeBootstrap(false)}
        capabilities={baseCaps}
        preferences={basePrefs}
        remoteMonitor={baseRemote}
        updateStatus={baseUpdate}
        locale="zh-CN"
        onChangePreferences={() => {}}
        onChangeRemoteMonitor={() => {}}
        onRefreshBootstrap={async () => {}}
        onSetLocale={() => {}}
        onCheckUpdates={async () => {}}
        onNotify={() => {}}
      />,
    );

    const detailEl = screen.getByText('安装迁移版本需要的 JDK；具体版本在实例环境准备中解析。');
    const modportBtn = screen.getByRole('button', { name: '安装到 ModPort 目录（推荐）' });
    const statusBadge = screen.getByText('需准备');
    const mirrorLabel = screen.getByText('下载源');
    const mirrorHint = screen.getByText('Temurin JDK 21 LTS · 约 200 MB');
    const mirrorSelect = screen.getByLabelText('下载源');

    // Title & status share the header row; detail text is never in the same horizontal flex row as action buttons.
    expect(statusBadge.parentElement).toContainElement(screen.getByText('Java'));
    expect(detailEl.parentElement).not.toContainElement(modportBtn);
    expect(detailEl.className).not.toContain('break-all');

    // Download source label and package hint share a header row above the full-width select.
    expect(mirrorLabel.parentElement).toContainElement(mirrorHint);
    expect(mirrorLabel.parentElement).not.toContainElement(mirrorSelect);
  });

  it('shows live download progress, stall mirror-switch, cancel button, and sidebar progress badge', async () => {
    const stalledJob: JavaInstallStatus = {
      active: true,
      state: 'running',
      stage: 'downloading',
      scope: 'modport',
      mirror_preference: 'auto',
      mirror_id: 'tuna',
      source_host: 'mirrors.tuna.tsinghua.edu.cn',
      fallback_used: false,
      attempt: 1,
      total_attempts: 2,
      downloaded_bytes: 50 * 1024 * 1024,
      total_bytes: 200 * 1024 * 1024,
      percent: 25,
      speed_bps: 20 * 1024,
      eta_seconds: 7500,
      elapsed_seconds: 32,
      extracted_entries: 0,
      total_entries: null,
      stalled: true,
      message: null,
      error: null,
      error_stage: null,
      started_at: 100,
      updated_at: 132,
      finished_at: null,
    };

    const startSpy = vi.spyOn(api, 'startJavaInstall').mockResolvedValue({
      started: true,
      message: '已开始在后台安装 JDK 21。',
      java_install: { ...stalledJob, mirror_id: 'adoptium', stalled: false },
      environment: { ready: false, checks: [] },
    });
    const cancelSpy = vi.spyOn(api, 'cancelJavaInstall').mockResolvedValue({
      ...stalledJob,
      state: 'cancelling',
    });
    const onJavaChange = vi.fn();

    render(
      <>
        <SidebarRail
          bootstrap={makeBootstrap(false)}
          capabilities={baseCaps}
          runs={[]}
          activeRunId={null}
          activeView="settings"
          locale="zh-CN"
          javaInstall={stalledJob}
          mobileOpen={false}
          onCloseMobile={() => {}}
          onSelectRun={() => {}}
          onNavigate={() => {}}
          onOpenSettingsTab={() => {}}
          onRefresh={() => {}}
          onOpenWiki={() => {}}
          onToggleLanguage={() => {}}
          onToggleThemeStudio={() => {}}
          themeStudioOpen={false}
          onLogout={() => {}}
        />
        <EnvironmentTab
          bootstrap={makeBootstrap(false)}
          capabilities={baseCaps}
          preferences={basePrefs}
          remoteMonitor={baseRemote}
          updateStatus={baseUpdate}
          locale="zh-CN"
          javaInstall={stalledJob}
          onJavaInstallChange={onJavaChange}
          onChangePreferences={() => {}}
          onChangeRemoteMonitor={() => {}}
          onRefreshBootstrap={async () => {}}
          onSetLocale={() => {}}
          onCheckUpdates={async () => {}}
          onNotify={() => {}}
        />
      </>,
    );

    expect(screen.getByTestId('java-install-progress')).toBeInTheDocument();
    expect(screen.getByText(/50\.00 MB \/ 200\.00 MB \(25%\)/)).toBeInTheDocument();
    expect(screen.getByText(/20\.0 KB\/s/)).toBeInTheDocument();
    expect(screen.getByText(/当前下载速度较慢或暂时无响应/)).toBeInTheDocument();
    expect(screen.getByText('安装 Java')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '切换到Adoptium 官方源重试' }));
    await waitFor(() => {
      expect(startSpy).toHaveBeenCalledWith({
        scope: 'modport',
        mirror: 'adoptium',
        replace_active: true,
      });
    });

    fireEvent.click(screen.getByRole('button', { name: '取消安装' }));
    await waitFor(() => {
      expect(cancelSpy).toHaveBeenCalledTimes(1);
    });
  });

  it('displays persistent inline failure card with stage diagnostics and retry actions', () => {
    const failedJob: JavaInstallStatus = {
      active: false,
      state: 'failed',
      stage: 'failed',
      scope: 'modport',
      mirror_preference: 'auto',
      mirror_id: 'adoptium',
      source_host: 'github.com',
      fallback_used: true,
      attempt: 2,
      total_attempts: 2,
      downloaded_bytes: 1024,
      total_bytes: 200 * 1024 * 1024,
      percent: 0,
      speed_bps: null,
      eta_seconds: null,
      elapsed_seconds: 40,
      extracted_entries: 0,
      total_entries: null,
      stalled: false,
      message: null,
      error: 'Download timed out',
      error_stage: 'downloading',
      started_at: 100,
      updated_at: 140,
      finished_at: 140,
    };

    render(
      <EnvironmentTab
        bootstrap={makeBootstrap(false)}
        capabilities={baseCaps}
        preferences={basePrefs}
        remoteMonitor={baseRemote}
        updateStatus={baseUpdate}
        locale="zh-CN"
        javaInstall={failedJob}
        onJavaInstallChange={() => {}}
        onChangePreferences={() => {}}
        onChangeRemoteMonitor={() => {}}
        onRefreshBootstrap={async () => {}}
        onSetLocale={() => {}}
        onCheckUpdates={async () => {}}
        onNotify={() => {}}
      />,
    );

    expect(screen.getByTestId('java-install-error')).toBeInTheDocument();
    expect(screen.getByText('JDK 21 安装失败（停在「下载」阶段）')).toBeInTheDocument();
    expect(screen.getByText('Download timed out')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '切换到清华 TUNA 镜像重试' })).toBeInTheDocument();
  });
});

describe('EnvironmentTab Git setup actions and progress', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  const baseCaps: Capabilities = {
    create_run: true,
    rework_run: true,
    cancel_run: true,
    chat_supervisor: true,
    configure_providers: true,
    configure_roles: true,
    configure_billing: true,
    configure_environment: true,
    local_folder_picker: true,
    open_workspace: true,
    open_artifacts: true,
    open_data_dir: true,
    wiki_contribute: true,
    remote_monitor_control: true,
    app_updates: true,
  };

  const basePrefs: PreferencesSettings = {
    max_parallel_coders: 3,
    default_workspace_mode: 'git_worktree',
    watchdog_enabled: true,
    remote_monitor_host: '127.0.0.1',
    remote_monitor_port: 8740,
  };

  const baseRemote: RemoteMonitorStatus = {
    enabled: false,
    host: '127.0.0.1',
    port: 8740,
    url: null,
    token: null,
  };

  const baseUpdate: UpdateStatus = {
    status: 'idle',
    currentVersion: '2.0.0',
    latestVersion: null,
    releaseUrl: null,
    checkedAt: null,
    errorCode: null,
  };

  function makeGitBootstrap(gitReady: boolean, platformName: string = 'Windows'): BootstrapResponse {
    return {
      mode: 'desktop',
      auth_state: 'authenticated',
      capabilities: baseCaps,
      app_version: '2.0.0',
      workflow_version: 1,
      platform: platformName,
      data_root: '/tmp/modport',
      environment: {
        ready: gitReady,
        checks: [
          gitReady
            ? {
                id: 'git',
                label: 'Git',
                ready: true,
                detail: 'C:\\Program Files\\Git\\cmd\\git.exe · Git 2.49.0 (自定义)',
                source: 'custom',
              }
            : {
                id: 'git',
                label: 'Git',
                ready: false,
                detail: '安装 Git 并加入 PATH；仓库识别只读取代码声明。',
                action: 'install_git_modport',
                action_label: '安装到 ModPort 目录（推荐）',
                secondary_action: 'install_git_global',
                secondary_action_label: '安装到全局',
              },
        ],
      },
      recent_runs: [],
    };
  }

  it('offers ModPort, Global, mirror selection, and Local Git actions and custom reset when ready', async () => {
    const startGitSpy = vi.spyOn(api, 'startGitInstall').mockResolvedValue({
      started: true,
      message: '已开始在后台安装便携 Git。',
      git_install: {
        active: false,
        state: 'succeeded',
        stage: 'succeeded',
        scope: 'modport',
        mirror_preference: 'auto',
        mirror_id: 'npmmirror',
        source_host: 'registry.npmmirror.com',
        fallback_used: false,
        attempt: 1,
        total_attempts: 3,
        downloaded_bytes: 0,
        total_bytes: null,
        percent: 100,
        speed_bps: null,
        eta_seconds: null,
        elapsed_seconds: 1.0,
        extracted_entries: 0,
        total_entries: null,
        stalled: false,
        message: 'Git 已安装到 ModPort 目录',
        error: null,
        error_stage: null,
        started_at: 100,
        updated_at: 101,
        finished_at: 101,
      },
      environment: { ready: true, checks: [] },
    });
    const selectGitSpy = vi.spyOn(getBridge(), 'selectGitDirectory').mockResolvedValue({
      cancelled: false,
      git_home: 'D:\\Git',
      git_executable: 'D:\\Git\\cmd\\git.exe',
      version: '2.49.0',
      detail: 'D:\\Git\\cmd\\git.exe · Git 2.49.0 (自定义)',
      message: '已绑定本地 Git：D:\\Git\\cmd\\git.exe · Git 2.49.0 (自定义)',
      environment: { ready: true, checks: [] },
    });
    const clearGitSpy = vi.spyOn(api, 'clearCustomGit').mockResolvedValue({
      message: '已清除自定义 Git 配置，恢复自动检测。',
      environment: { ready: false, checks: [] },
    });
    const onRefresh = vi.fn().mockResolvedValue(undefined);
    const onNotify = vi.fn();

    const { rerender } = render(
      <EnvironmentTab
        bootstrap={makeGitBootstrap(false, 'Windows')}
        capabilities={baseCaps}
        preferences={basePrefs}
        remoteMonitor={baseRemote}
        updateStatus={baseUpdate}
        locale="zh-CN"
        onChangePreferences={() => {}}
        onChangeRemoteMonitor={() => {}}
        onRefreshBootstrap={onRefresh}
        onSetLocale={() => {}}
        onCheckUpdates={async () => {}}
        onNotify={onNotify}
      />,
    );

    const mirrorSelect = screen.getByLabelText('下载源');
    fireEvent.change(mirrorSelect, { target: { value: 'huaweicloud' } });
    fireEvent.click(screen.getByRole('button', { name: '安装到 ModPort 目录（推荐）' }));
    await waitFor(() => {
      expect(startGitSpy).toHaveBeenCalledWith({
        scope: 'modport',
        mirror: 'huaweicloud',
        replace_active: false,
      });
    });

    fireEvent.click(screen.getByRole('button', { name: '选择已有 Git 目录…' }));
    await waitFor(() => {
      expect(selectGitSpy).toHaveBeenCalledTimes(1);
    });

    rerender(
      <EnvironmentTab
        bootstrap={makeGitBootstrap(true, 'Windows')}
        capabilities={baseCaps}
        preferences={basePrefs}
        remoteMonitor={baseRemote}
        updateStatus={baseUpdate}
        locale="zh-CN"
        onChangePreferences={() => {}}
        onChangeRemoteMonitor={() => {}}
        onRefreshBootstrap={onRefresh}
        onSetLocale={() => {}}
        onCheckUpdates={async () => {}}
        onNotify={onNotify}
      />,
    );

    expect(screen.getByRole('button', { name: '更换本地 Git' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '恢复自动检测' }));
    await waitFor(() => {
      expect(clearGitSpy).toHaveBeenCalledTimes(1);
    });
  });
});

describe('SettingsView provider removal and stale role/fallback/stage reconciliation', () => {
  afterEach(() => {
    cleanup();
    window.localStorage.clear();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  const openaiProvider: ProviderSpec = {
    id: 'openai',
    name: 'OpenAI',
    api_type: 'openai',
    base_url: 'http://127.0.0.1:8317/v1',
    api_key_configured: true,
    models: [
      { id: 'gpt-6-luna', context_window: 200000, max_output_tokens: 16384, reasoning_efforts: ['low', 'medium', 'high'] },
      { id: 'gpt-6.1-terra', context_window: 200000, max_output_tokens: 16384, reasoning_efforts: ['low', 'medium', 'high'] },
    ],
  };

  const bailianProvider: ProviderSpec = {
    id: 'bailian',
    name: 'Alibaba Bailian',
    api_type: 'openai-compatible',
    base_url: 'https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
    api_key_configured: false,
    models: [
      { id: 'deepseek-v4-flash-0731', context_window: 1000000, max_output_tokens: 393216, reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max'] },
      { id: 'deepseek-v4.1-flash', context_window: 1000000, max_output_tokens: 393216, reasoning_efforts: ['max'] },
    ],
  };

  const caps: Capabilities = {
    create_run: true,
    rework_run: true,
    cancel_run: true,
    chat_supervisor: true,
    configure_providers: true,
    configure_roles: true,
    configure_billing: true,
    configure_environment: true,
    local_folder_picker: true,
    open_workspace: true,
    open_artifacts: true,
    open_data_dir: true,
    wiki_contribute: true,
    remote_monitor_control: true,
    app_updates: true,
  };

  const update: UpdateStatus = {
    status: 'idle',
    currentVersion: '2.0.0',
    latestVersion: null,
    releaseUrl: null,
    checkedAt: null,
    errorCode: null,
  };

  it('reconciles default, roles, fallbacks, and stage overrides when removing a saved provider so save succeeds', async () => {
    const initialSettings: ModelSettingsResponse = {
      providers: [openaiProvider, bailianProvider],
      model_config: {
        default: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
        roles: {
          planner: {
            model: 'openai/gpt-6.1-terra',
            reasoning_effort: 'high',
            fallback: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
          },
          coder: { model: 'openai/gpt-6.1-terra', reasoning_effort: 'high' },
          subagent: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
          contract_review: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
          supervisor: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
          summary: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
        },
        stages: {
          escalation_audit: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
        },
      },
      unlimited_budget: false,
      billing: {
        currency: 'USD',
        soft_alert_usd: 15,
        default_max_hours: 4,
        default_max_tokens: 5_000_000,
        prices: {},
      },
      preferences: {
        max_parallel_coders: 3,
        default_workspace_mode: 'git_worktree',
        watchdog_enabled: true,
        remote_monitor_host: '127.0.0.1',
        remote_monitor_port: 8740,
      },
    };

    vi.spyOn(api, 'getModelSettings').mockResolvedValue(initialSettings);
    vi.spyOn(api, 'getUsageSummary').mockResolvedValue({
      days: 7,
      total_tokens: 0,
      input_tokens: 0,
      cache_read_input_tokens: 0,
      cache_creation_input_tokens: 0,
      total_input_tokens: 0,
      output_tokens: 0,
      reasoning_tokens: 0,
      runs_counted: 0,
      runs_incomplete: 0,
      by_model: {},
    });
    vi.spyOn(api, 'getRemoteMonitor').mockResolvedValue({
      enabled: false,
      host: '127.0.0.1',
      port: 8740,
      url: null,
      token: null,
    });
    const saveSpy = vi.spyOn(api, 'saveModelSettings').mockImplementation(async (body) => ({
      ...initialSettings,
      providers: body.providers,
      model_config: body.model_config,
    }));
    const onNotify = vi.fn();

    render(
      <SettingsView
        bootstrap={null}
        capabilities={caps}
        locale="zh-CN"
        updateStatus={update}
        onSetLocale={() => {}}
        onCheckUpdates={async () => {}}
        onRefreshBootstrap={async () => {}}
        onNotify={onNotify}
      />,
    );

    const removeButtons = await screen.findAllByRole('button', { name: '移除连接' });
    expect(removeButtons).toHaveLength(2);

    // First click arms button (turns solid red confirm state) without removing yet
    fireEvent.click(removeButtons[1]);
    expect(screen.getByText('Alibaba Bailian')).toBeInTheDocument();
    const armedConfirmBtn = screen.getByRole('button', { name: '确认移除' });
    expect(armedConfirmBtn).toHaveAttribute('data-armed', 'true');

    // Second click removes immediately
    fireEvent.click(armedConfirmBtn);

    await waitFor(() => {
      expect(screen.queryByText('Alibaba Bailian')).toBeNull();
    });

    fireEvent.click(screen.getByRole('button', { name: '保存设置' }));
    await waitFor(() => {
      expect(saveSpy).toHaveBeenCalledTimes(1);
    });

    const savedPayload = saveSpy.mock.calls[0][0];
    expect(savedPayload.providers.map((p) => p.id)).toEqual(['openai']);
    expect(findInvalidModelRefs(savedPayload.model_config, savedPayload.providers)).toEqual([]);
    expect(JSON.stringify(savedPayload.model_config)).not.toContain('bailian/deepseek-v4-flash-0731');
    expect(savedPayload.model_config.default).toEqual({
      model: 'openai/gpt-6.1-terra',
      reasoning_effort: 'high',
    });
    expect(savedPayload.model_config.roles?.planner?.fallback).toBeUndefined();
    expect(savedPayload.model_config.roles?.subagent).toEqual({
      model: 'openai/gpt-6.1-terra',
      reasoning_effort: 'high',
    });
    expect(savedPayload.model_config.stages).toEqual({});
  });

  it('never fakes valid <select> options for stale models, hidden fallbacks, or extra stages', () => {
    const staleConfig: ModelConfig = {
      default: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
      roles: {
        planner: {
          model: 'openai/gpt-6.1-terra',
          reasoning_effort: 'high',
          fallback: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
        },
        coder: { model: 'openai/gpt-6.1-terra', reasoning_effort: 'high' },
        contract_review: { model: 'openai/gpt-6.1-terra', reasoning_effort: 'high' },
        supervisor: { model: 'openai/gpt-6.1-terra', reasoning_effort: 'high' },
        summary: { model: 'openai/gpt-6.1-terra', reasoning_effort: 'high' },
      },
      stages: {
        escalation_audit: { model: 'bailian/deepseek-v4-flash-0731', reasoning_effort: 'xhigh' },
      },
    };

    const activeFb = findActiveFallback(staleConfig, [
      { id: 'openai/gpt-6-luna', providerId: 'openai', modelId: 'gpt-6-luna', efforts: ['low', 'medium', 'high'] },
      { id: 'openai/gpt-6.1-terra', providerId: 'openai', modelId: 'gpt-6.1-terra', efforts: ['low', 'medium', 'high'] },
    ]);
    expect(activeFb?.model).toBe('bailian/deepseek-v4-flash-0731');

    const onChange = vi.fn();
    render(
      <RolesTab
        providers={[openaiProvider]}
        modelConfig={staleConfig}
        onChangeModelConfig={onChange}
        onOpenStageOverrides={() => {}}
      />,
    );

    // Inline alert appears with auto-fix button
    expect(screen.getByRole('alert')).toBeInTheDocument();
    const unavailableOptions = screen.getAllByText('bailian/deepseek-v4-flash-0731（未配置 / 已移除）');
    // Both default role select and global fallback select surface the missing model explicitly
    expect(unavailableOptions.length).toBeGreaterThanOrEqual(2);

    // Selecting the VERY FIRST catalog option on the stale default select fires onChange
    const selects = screen.getAllByRole('combobox') as HTMLSelectElement[];
    const staleDefaultSelect = selects.find((el) => el.value === 'bailian/deepseek-v4-flash-0731')!;
    expect(staleDefaultSelect).toBeDefined();
    fireEvent.change(staleDefaultSelect, { target: { value: 'openai/gpt-6-luna' } });
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange.mock.calls[0][0].default.model).toBe('openai/gpt-6-luna');

    // Auto-fix resolves all remaining stale roles, fallbacks, and hidden stages
    fireEvent.click(screen.getByRole('button', { name: '自动修复失效项' }));
    const fixedConfig = onChange.mock.calls[1][0] as ModelConfig;
    expect(findInvalidModelRefs(fixedConfig, [openaiProvider])).toEqual([]);
    expect(fixedConfig.roles?.planner?.fallback).toBeUndefined();
    expect(fixedConfig.stages).toEqual({});

    // StageOverridesModal renders extra stages like escalation_audit and allows clearing them
    const onChangeStages = vi.fn();
    render(
      <StageOverridesModal
        open={true}
        onOpenChange={() => {}}
        providers={[openaiProvider]}
        modelConfig={staleConfig}
        onChangeStages={onChangeStages}
      />,
    );
    expect(screen.getByText('escalation_audit')).toBeInTheDocument();
    const modalSelects = screen.getAllByRole('combobox') as HTMLSelectElement[];
    const escalationSelect = modalSelects.find(
      (el) => el.value === 'bailian/deepseek-v4-flash-0731' && Array.from(el.options).some((o) => o.value === ''),
    )!;
    expect(escalationSelect).toBeDefined();
    fireEvent.change(escalationSelect, { target: { value: '' } });
    expect(onChangeStages).toHaveBeenCalledWith({});

    // Verify reconcileModelConfig drops duplicate fallback when primary migrates onto fallback
    const dupFbConfig: ModelConfig = {
      default: {
        model: 'bailian/deepseek-v4-flash-0731',
        reasoning_effort: 'high',
        fallback: { model: 'openai/gpt-6-luna', reasoning_effort: 'high' },
      },
      roles: {},
      stages: {},
    };
    const reconciled = reconcileModelConfig(dupFbConfig, [openaiProvider]);
    expect(reconciled.modelConfig.default).toEqual({
      model: 'openai/gpt-6-luna',
      reasoning_effort: 'high',
    });
    expect(findInvalidModelRefs(reconciled.modelConfig, [openaiProvider])).toEqual([]);
  });
});

describe('ProvidersTab probe feedback', () => {
  it('renders full server error details in a wrapping alert without truncating HTTP 401 reasons', async () => {
    const detailedError =
      'HTTP 401: Incorrect API key provided: [REDACTED]. You can find your API key at https://platform.openai.com/account/api-keys. (invalid_api_key)';
    const probeSpy = vi.spyOn(api, 'probeProvider').mockResolvedValue({
      ok: false,
      status: 401,
      latency_ms: 48,
      models: [],
      detail: detailedError,
    });

    const provider: ProviderSpec = {
      id: 'openai',
      name: 'OpenAI',
      api_type: 'openai',
      base_url: 'https://api.openai.com/v1',
      api_key_configured: true,
      models: [
        {
          id: 'gpt-6-luna',
          context_window: 1050000,
          max_output_tokens: 128000,
          reasoning_efforts: ['high'],
        },
      ],
    };

    render(
      <ProvidersTab
        providers={[provider]}
        onChangeProviders={() => {}}
        onNotify={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '测试连通性' }));

    await waitFor(() => {
      expect(probeSpy).toHaveBeenCalledTimes(1);
    });

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe(`连接测试失败 · ${detailedError}`);
    expect(alert.className).toContain('break-words');
    expect(alert.className).toContain('select-text');
    expect(alert.className).not.toContain('truncate');
    expect(alert.className).not.toContain('line-clamp');
  });
});

describe('ProvidersTab interactive controls (two-click remove, /models read & search, context presets, reasoning chips)', () => {
  afterEach(() => {
    cleanup();
    window.localStorage.clear();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  function makeProviders(): ProviderSpec[] {
    return [
      {
        id: 'openai',
        name: 'OpenAI',
        api_type: 'openai',
        base_url: 'https://api.openai.com/v1',
        api_key_configured: true,
        models: [
          {
            id: 'gpt-5.4',
            context_window: 200000,
            max_output_tokens: 32768,
            reasoning_efforts: ['high'],
          },
        ],
      },
      {
        id: 'bailian',
        name: 'Alibaba Bailian',
        api_type: 'openai-compatible',
        base_url: 'https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
        api_key_configured: false,
        models: [
          {
            id: 'deepseek-v4-flash-0731',
            context_window: 1000000,
            max_output_tokens: 393216,
            reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max'],
          },
        ],
      },
    ];
  }

  function Harness({
    initial = makeProviders(),
    onNotify = vi.fn(),
  }: {
    initial?: ProviderSpec[];
    onNotify?: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
  }) {
    const [providers, setProviders] = useState<ProviderSpec[]>(initial);
    return (
      <ProvidersTab
        providers={providers}
        onChangeProviders={(next) => setProviders(next)}
        onNotify={onNotify}
      />
    );
  }

  it('uses two-click remove confirmation that arms red on first click, disarms on outside click, and removes on second click', () => {
    render(<Harness />);
    const removeBtns = screen.getAllByRole('button', { name: '移除连接' });
    expect(removeBtns).toHaveLength(2);

    // Click once -> arms solid red without removing
    fireEvent.click(removeBtns[1]);
    const armed = screen.getByRole('button', { name: '确认移除' });
    expect(armed).toHaveAttribute('data-armed', 'true');
    expect(armed.className).toContain('bg-oxide');
    expect(screen.getByText('Alibaba Bailian')).toBeInTheDocument();

    // Pointer down outside -> disarms cleanly back to idle
    fireEvent.pointerDown(document.body);
    expect(screen.queryByRole('button', { name: '确认移除' })).toBeNull();
    expect(screen.getAllByRole('button', { name: '移除连接' })).toHaveLength(2);

    // Click twice -> removes immediately
    const freshBtns = screen.getAllByRole('button', { name: '移除连接' });
    fireEvent.click(freshBtns[1]);
    fireEvent.click(screen.getByRole('button', { name: '确认移除' }));
    expect(screen.queryByText('Alibaba Bailian')).toBeNull();
  });

  it('reads /models without flooding configured rows and lets users search & pick from the Model ID dropdown', async () => {
    const manyModels = [
      ...Array.from({ length: 118 }, (_, i) => `vendor/model-${String(i + 1).padStart(3, '0')}`),
      'deepseek-v4.1-flash',
      'gpt-6-astra',
    ];
    const probeSpy = vi.spyOn(api, 'probeProvider').mockResolvedValue({
      ok: true,
      status: 200,
      latency_ms: 35,
      models: manyModels,
      detail: '连接成功',
    });

    render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: /从 \/models 读取/ }));
    await waitFor(() => {
      expect(probeSpy).toHaveBeenCalledTimes(1);
      expect(screen.getByText(/已读取 120 个模型/)).toBeInTheDocument();
    });

    // Configured model count stays 1 (NOT flooded with 120 rows!)
    expect(screen.getAllByText('1 个模型')).toHaveLength(2);
    expect(screen.queryByText('vendor/model-001')).toBeNull();

    // Enter edit mode and open the Model ID dropdown arrow
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    fireEvent.click(screen.getByRole('button', { name: '从已读取的模型中选择' }));

    const searchInput = screen.getByPlaceholderText('搜索模型 ID…');
    expect(searchInput).toBeInTheDocument();
    fireEvent.change(searchInput, { target: { value: 'deepseek 4.1' } });

    const option = screen.getByRole('option', { name: /deepseek-v4\.1-flash/ });
    fireEvent.click(option);

    expect(screen.queryByPlaceholderText('搜索模型 ID…')).toBeNull();
    expect(screen.getByLabelText('模型 ID')).toHaveValue('deepseek-v4.1-flash');
  });

  it('allows reading /models directly from the Model ID dropdown empty state', async () => {
    const probeSpy = vi.spyOn(api, 'probeProvider').mockResolvedValue({
      ok: true,
      status: 200,
      latency_ms: 21,
      models: ['claude-sonnet-4-6', 'gpt-6-luna'],
      detail: '连接成功',
    });

    render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    fireEvent.click(screen.getByRole('button', { name: '从已读取的模型中选择' }));

    const readNowBtn = screen.getByRole('button', { name: '立即读取 /models' });
    fireEvent.click(readNowBtn);
    await waitFor(() => {
      expect(probeSpy).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('option', { name: /claude-sonnet-4-6/ })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('option', { name: /claude-sonnet-4-6/ }));
    expect(screen.getByLabelText('模型 ID')).toHaveValue('claude-sonnet-4-6');
  });

  it('defaults Model ID input to live search on click/focus and persists /models cache across remounts without re-reading', async () => {
    const probeSpy = vi.spyOn(api, 'probeProvider').mockResolvedValue({
      ok: true,
      status: 200,
      latency_ms: 19,
      models: ['beam-free', 'claude-haiku-5-5', 'deepseek-v4.1-flash', 'gpt-6-astra', 'gpt-6-luna'],
      detail: '连接成功',
    });

    const firstRender = render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: /从 \/models 读取/ }));
    await waitFor(() => {
      expect(probeSpy).toHaveBeenCalledTimes(1);
      expect(screen.getByText(/已读取 5 个模型/)).toBeInTheDocument();
    });

    // Simulate switching away from the Providers tab / closing Settings and returning
    firstRender.unmount();
    render(<Harness />);

    // Cached count badge is still present and no second /models request is needed
    expect(probeSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: /从 \/models 读取/ })).toHaveTextContent('5');

    // Enter edit mode and click directly into the Model ID input (not the chevron)
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    const modelInput = screen.getByLabelText('模型 ID');
    expect(modelInput).toHaveValue('gpt-5.4');

    fireEvent.focus(modelInput);
    expect(modelInput).toHaveAttribute('placeholder', '搜索模型 ID…');
    expect(modelInput).toHaveValue('');
    expect(screen.getByRole('option', { name: /gpt-6-luna/ })).toBeInTheDocument();
    expect(probeSpy).toHaveBeenCalledTimes(1);

    // Typing automatically filters matching model names; Escape cancels without corrupting current ID
    fireEvent.change(modelInput, { target: { value: 'claude' } });
    expect(within(screen.getByRole('listbox')).getAllByRole('option')).toHaveLength(1);
    expect(screen.getByRole('option', { name: /claude-haiku-5-5/ })).toBeInTheDocument();
    fireEvent.keyDown(modelInput, { key: 'Escape' });
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(modelInput).toHaveValue('gpt-5.4');

    // Click into input again, type to filter, and press Enter to pick the top match
    fireEvent.click(modelInput);
    fireEvent.change(modelInput, { target: { value: 'gpt-6-l' } });
    expect(within(screen.getByRole('listbox')).getAllByRole('option')).toHaveLength(1);
    fireEvent.keyDown(modelInput, { key: 'Enter' });
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(modelInput).toHaveValue('gpt-6-luna');

    // Custom model ID not in /models can still be typed and committed cleanly
    fireEvent.click(modelInput);
    fireEvent.change(modelInput, { target: { value: 'my-custom-finetune' } });
    fireEvent.click(screen.getByRole('button', { name: /使用自定义模型 ID「my-custom-finetune」/ }));
    expect(modelInput).toHaveValue('my-custom-finetune');
    expect(probeSpy).toHaveBeenCalledTimes(1);
  });

  it('provides only 100K/272K/1M context presets linked with max output while preserving direct numeric entry', () => {
    render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));

    const ctxInput = screen.getByLabelText('上下文窗口 · Tokens');
    const maxOutputInput = screen.getByLabelText('最大输出 · Tokens');
    expect(ctxInput).toHaveValue(200000);
    expect(maxOutputInput).toHaveValue(32768);

    fireEvent.click(screen.getByRole('button', { name: '选择常见上下文窗口档位' }));
    const listbox = screen.getByRole('listbox', { name: '常见上下文档位 · 联动最大输出' });
    const options = within(listbox).getAllByRole('option');
    expect(options).toHaveLength(3);
    expect(options.map((el) => el.textContent)).toEqual([
      '100K最大输出 16,000',
      '272K最大输出 32,000',
      '1M最大输出 128,000',
    ]);

    fireEvent.click(screen.getByRole('option', { name: /100K/ }));
    expect(ctxInput).toHaveValue(100000);
    expect(maxOutputInput).toHaveValue(16000);

    fireEvent.click(screen.getByRole('button', { name: '选择常见上下文窗口档位' }));
    fireEvent.click(screen.getByRole('option', { name: /272K/ }));
    expect(ctxInput).toHaveValue(272000);
    expect(maxOutputInput).toHaveValue(32000);

    fireEvent.click(screen.getByRole('button', { name: '选择常见上下文窗口档位' }));
    fireEvent.click(screen.getByRole('option', { name: /^1M/ }));
    expect(ctxInput).toHaveValue(1000000);
    expect(maxOutputInput).toHaveValue(128000);

    // Direct numeric entry remains independent
    fireEvent.change(ctxInput, { target: { value: '131072' } });
    expect(ctxInput).toHaveValue(131072);
    expect(maxOutputInput).toHaveValue(128000);

    fireEvent.change(maxOutputInput, { target: { value: '64000' } });
    expect(maxOutputInput).toHaveValue(64000);
  });

  it('inherits reasoning efforts from the model directly above when adding a model under a connection', () => {
    const initial = makeProviders();
    initial[0].models = [
      {
        id: 'gpt-5.4',
        context_window: 272_000,
        max_output_tokens: 32_000,
        reasoning_efforts: ['low', 'medium', 'high', 'budget_16k'],
      },
    ];
    render(<Harness initial={initial} />);

    // Add second model -> inherits ['low', 'medium', 'high', 'budget_16k'] from model above
    fireEvent.click(screen.getByRole('button', { name: '添加模型' }));
    expect(screen.getByLabelText('模型 ID')).toHaveValue('custom-model-2');
    expect(screen.getByLabelText('上下文窗口 · Tokens')).toHaveValue(272000);
    expect(screen.getByLabelText('最大输出 · Tokens')).toHaveValue(32000);
    expect(screen.getByRole('button', { name: 'None' })).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByRole('button', { name: 'Low' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: 'Medium' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: 'High' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: '移除 budget_16k' })).toBeInTheDocument();

    // Mutate second model's reasoning efforts without affecting first model
    fireEvent.click(screen.getByRole('button', { name: 'Low' }));
    fireEvent.click(screen.getByRole('button', { name: 'Max' }));
    fireEvent.click(screen.getByRole('button', { name: '完成' }));
    expect(screen.getByText('low, medium, high, budget_16k')).toBeInTheDocument();
    expect(screen.getByText('medium, high, max, budget_16k')).toBeInTheDocument();

    // Add third model -> inherits from the second model directly above it
    fireEvent.click(screen.getByRole('button', { name: '添加模型' }));
    expect(screen.getByLabelText('模型 ID')).toHaveValue('custom-model-3');
    expect(screen.getByRole('button', { name: 'Low' })).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByRole('button', { name: 'Medium' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: 'High' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: 'Max' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: '移除 budget_16k' })).toBeInTheDocument();

    // Clear all reasoning efforts on third model -> fourth model falls back to ['none']
    fireEvent.click(screen.getByRole('button', { name: 'Medium' }));
    fireEvent.click(screen.getByRole('button', { name: 'High' }));
    fireEvent.click(screen.getByRole('button', { name: 'Max' }));
    fireEvent.click(screen.getByRole('button', { name: '移除 budget_16k' }));
    fireEvent.click(screen.getByRole('button', { name: '添加模型' }));
    expect(screen.getByLabelText('模型 ID')).toHaveValue('custom-model-4');
    expect(screen.getByRole('button', { name: 'None' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: 'High' })).toHaveAttribute('aria-pressed', 'false');
  });

  it('toggles reasoning effort buttons and morphs the custom icon into an inline input for custom values', () => {
    render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));

    const noneBtn = screen.getByRole('button', { name: 'None' });
    const lowBtn = screen.getByRole('button', { name: 'Low' });
    const mediumBtn = screen.getByRole('button', { name: 'Medium' });
    const highBtn = screen.getByRole('button', { name: 'High' });
    const xhighBtn = screen.getByRole('button', { name: 'X-High' });
    const maxBtn = screen.getByRole('button', { name: 'Max' });

    expect(highBtn).toHaveAttribute('aria-pressed', 'true');
    expect(lowBtn).toHaveAttribute('aria-pressed', 'false');
    expect(noneBtn).toHaveAttribute('aria-pressed', 'false');
    expect(mediumBtn).toHaveAttribute('aria-pressed', 'false');
    expect(xhighBtn).toHaveAttribute('aria-pressed', 'false');
    expect(maxBtn).toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(lowBtn);
    fireEvent.click(maxBtn);
    fireEvent.click(highBtn);

    expect(lowBtn).toHaveAttribute('aria-pressed', 'true');
    expect(maxBtn).toHaveAttribute('aria-pressed', 'true');
    expect(highBtn).toHaveAttribute('aria-pressed', 'false');

    // Click custom '+' icon -> transforms into inline text input
    fireEvent.click(screen.getByRole('button', { name: '添加自定义推理强度' }));
    const customInput = screen.getByRole('textbox', { name: '添加自定义推理强度' });
    expect(customInput).toBeInTheDocument();

    // Invalid input marks invalid without adding
    fireEvent.change(customInput, { target: { value: 'bad value!' } });
    fireEvent.keyDown(customInput, { key: 'Enter' });
    expect(customInput).toHaveAttribute('aria-invalid', 'true');

    // Valid custom effort commits as a removable lit chip and restores icon
    fireEvent.change(customInput, { target: { value: 'budget_16k' } });
    fireEvent.keyDown(customInput, { key: 'Enter' });
    expect(screen.queryByRole('textbox', { name: '添加自定义推理强度' })).toBeNull();
    const customChip = screen.getByRole('button', { name: '移除 budget_16k' });
    expect(customChip).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '完成' }));
    expect(screen.getByText('low, max, budget_16k')).toBeInTheDocument();

    // Re-edit and click custom chip to remove it
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    fireEvent.click(screen.getByRole('button', { name: '移除 budget_16k' }));
    fireEvent.click(screen.getByRole('button', { name: '完成' }));
    expect(screen.getByText('low, max')).toBeInTheDocument();
  });
});

describe('BillingTab layout order and context-tiered catalog pricing', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  const sampleProviders: ProviderSpec[] = [
    {
      id: 'openai',
      name: 'OpenAI',
      api_type: 'openai',
      base_url: 'https://api.openai.com/v1',
      models: [
        {
          id: 'gpt-5.4',
          context_window: 1_000_000,
          max_output_tokens: 32_768,
          reasoning_efforts: ['low', 'medium', 'high'],
        },
      ],
    },
    {
      id: 'bailian',
      name: '阿里云百炼',
      api_type: 'openai-compatible',
      base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
      models: [
        {
          id: 'qwen3-coder-flash',
          context_window: 1_000_000,
          max_output_tokens: 32_768,
          reasoning_efforts: ['none'],
        },
      ],
    },
  ];

  it('renders the 7-day local usage ledger above default execution budget and populates context tiers from public catalog', async () => {
    let currentBilling: BillingSettings = {
      currency: 'USD',
      soft_alert_usd: 15,
      default_max_hours: 4,
      default_max_tokens: 5_000_000,
      prices: {},
    };
    const fetchSpy = vi.spyOn(api, 'fetchModelPrices').mockResolvedValue({
      prices: {
        'openai/gpt-5.4': {
          input: 2.5,
          cache_read: 0.25,
          cache_write: 0.0,
          output: 15.0,
          tiers: [
            { min_context_tokens: 272_000, input: 5.0, cache_read: 0.5, cache_write: 0.0, output: 22.5 },
          ],
        },
        'bailian/qwen3-coder-flash': {
          input: 0.144,
          cache_read: 0.0288,
          cache_write: 0.18,
          output: 0.574,
          tiers: [
            { min_context_tokens: 32_000, input: 0.216, cache_read: 0.0432, cache_write: 0.27, output: 0.861 },
            { min_context_tokens: 128_000, input: 0.359, cache_read: 0.0718, cache_write: 0.4488, output: 1.434 },
          ],
        },
      },
      matched_sources: {
        'openai/gpt-5.4': 'models.dev',
        'bailian/qwen3-coder-flash': 'models.dev',
      },
      sources: ['models.dev', 'openrouter', 'litellm'],
      matched_count: 2,
      unmatched_models: [],
      errors: [],
    });
    const onNotify = vi.fn();

    const { container, rerender } = render(
      <BillingTab
        providers={sampleProviders}
        billing={currentBilling}
        unlimitedBudget={false}
        usageSummary={null}
        onChangeBilling={(next) => {
          currentBilling = next;
        }}
        onChangeUnlimited={() => {}}
        onNotify={onNotify}
      />,
    );

    const sections = Array.from(container.querySelectorAll('section[data-section]')).map((el) =>
      el.getAttribute('data-section'),
    );
    expect(sections).toEqual(['usage-ledger', 'default-budget', 'model-pricing']);

    fireEvent.click(screen.getByRole('button', { name: /从公开 API 查询单价/ }));
    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledTimes(1);
    });
    expect(currentBilling.prices?.['openai/gpt-5.4']?.tiers).toHaveLength(1);
    expect(currentBilling.prices?.['bailian/qwen3-coder-flash']?.tiers).toHaveLength(2);
    expect(onNotify).toHaveBeenCalledWith(
      'success',
      expect.stringContaining('models.dev / openrouter / litellm'),
    );

    rerender(
      <BillingTab
        providers={sampleProviders}
        billing={currentBilling}
        unlimitedBudget={false}
        usageSummary={null}
        onChangeBilling={(next) => {
          currentBilling = next;
        }}
        onChangeUnlimited={() => {}}
        onNotify={onNotify}
      />,
    );

    expect(screen.getByText('≤ 272k')).toBeInTheDocument();
    expect(screen.getByText('> 272k Tokens')).toBeInTheDocument();
    expect(screen.getByText('≤ 32k')).toBeInTheDocument();
    expect(screen.getByText('32k – 128k Tokens')).toBeInTheDocument();
    expect(screen.getByText('> 128k Tokens')).toBeInTheDocument();

    const removeButtons = screen.getAllByRole('button', { name: '移除此上下文档位' });
    expect(removeButtons).toHaveLength(3);
    fireEvent.click(removeButtons[0]);
    expect(currentBilling.prices?.['openai/gpt-5.4']?.tiers).toEqual([]);
  });

  it('toggles UTC off-peak pricing per model in ProvidersTab and configures UTC windows in BillingTab', async () => {
    let currentProviders: ProviderSpec[] = [
      {
        id: 'bailian',
        name: '阿里云百炼',
        api_type: 'openai-compatible',
        base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
        models: [
          {
            id: 'deepseek-v4-flash-0731',
            context_window: 131_072,
            max_output_tokens: 16_384,
            reasoning_efforts: ['none'],
            off_peak_pricing: false,
          },
        ],
      },
    ];

    const providersRender = render(
      <ProvidersTab
        providers={currentProviders}
        onChangeProviders={(next) => {
          currentProviders = next;
        }}
        onNotify={() => {}}
      />,
    );

    const toggle = screen.getByRole('switch', { name: '为 deepseek-v4-flash-0731 启用 UTC 闲时不同价' });
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    fireEvent.click(toggle);
    expect(currentProviders[0].models[0].off_peak_pricing).toBe(true);
    providersRender.unmount();

    let currentBilling: BillingSettings = {
      currency: 'USD',
      soft_alert_usd: 15,
      default_max_hours: 4,
      default_max_tokens: 5_000_000,
      prices: {},
    };
    const fetchSpy = vi.spyOn(api, 'fetchModelPrices').mockResolvedValue({
      prices: {
        'bailian/deepseek-v4-flash-0731': {
          input: 0.44,
          cache_read: 0.044,
          cache_write: 0.0,
          output: 1.32,
          off_peak: {
            windows: [{ start_utc: '14:00', end_utc: '00:00', weekdays: [1, 2, 3, 4, 5, 6, 7] }],
            input: 0.22,
            cache_read: 0.022,
            cache_write: 0.0,
            output: 0.66,
          },
        },
      },
      matched_sources: { 'bailian/deepseek-v4-flash-0731': 'litellm' },
      sources: ['models.dev', 'openrouter', 'litellm'],
      matched_count: 1,
      unmatched_models: [],
      errors: [],
    });

    const { container, rerender } = render(
      <BillingTab
        providers={currentProviders}
        billing={currentBilling}
        unlimitedBudget={false}
        usageSummary={null}
        onChangeBilling={(next) => {
          currentBilling = next;
        }}
        onChangeUnlimited={() => {}}
        onNotify={() => {}}
      />,
    );

    expect(container.querySelector('tr[data-off-peak-row="bailian/deepseek-v4-flash-0731"]')).not.toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /从公开 API 查询单价/ }));
    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          models: [expect.objectContaining({ key: 'bailian/deepseek-v4-flash-0731', off_peak_pricing: true })],
        }),
      );
    });
    expect(currentBilling.prices?.['bailian/deepseek-v4-flash-0731']?.off_peak?.input).toBe(0.22);

    rerender(
      <BillingTab
        providers={currentProviders}
        billing={currentBilling}
        unlimitedBudget={false}
        usageSummary={null}
        onChangeBilling={(next) => {
          currentBilling = next;
        }}
        onChangeUnlimited={() => {}}
        onNotify={() => {}}
      />,
    );

    const startInput = screen.getByLabelText('deepseek-v4-flash-0731 UTC 闲时开始时间') as HTMLInputElement;
    expect(startInput.value).toBe('14:00');
    fireEvent.click(screen.getByRole('button', { name: /添加时段/ }));
    expect(currentBilling.prices?.['bailian/deepseek-v4-flash-0731']?.off_peak?.windows).toHaveLength(2);
  });
});

describe('RolesTab role labels and quick-sync shortcuts', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  const providers: ProviderSpec[] = [
    {
      id: 'openai',
      name: 'OpenAI',
      api_type: 'openai',
      base_url: 'https://api.openai.com/v1',
      models: [
        {
          id: 'gpt-6.2-sol',
          context_window: 272_000,
          max_output_tokens: 32_768,
          reasoning_efforts: ['medium', 'high'],
        },
        {
          id: 'gpt-6.1-terra',
          context_window: 272_000,
          max_output_tokens: 32_768,
          reasoning_efforts: ['low', 'high'],
        },
      ],
    },
    {
      id: 'bailian',
      name: 'Alibaba Bailian',
      api_type: 'openai-compatible',
      base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
      models: [
        {
          id: 'deepseek-v4.1-flash',
          context_window: 1_000_000,
          max_output_tokens: 32_768,
          reasoning_efforts: ['none'],
        },
      ],
    },
  ];

  function RolesHarness({ initial }: { initial: ModelConfig }) {
    const [cfg, setCfg] = useState<ModelConfig>(initial);
    return (
      <RolesTab
        providers={providers}
        modelConfig={cfg}
        onChangeModelConfig={setCfg}
        onOpenStageOverrides={() => {}}
      />
    );
  }

  it('uses 默认 fallback 模型 and supports 同主编码 / 同架构规划 live inheritance', () => {
    const initial: ModelConfig = {
      default: { model: 'bailian/deepseek-v4.1-flash', reasoning_effort: 'none' },
      roles: {
        planner: { model: 'openai/gpt-6.2-sol', reasoning_effort: 'high' },
        coder: { model: 'openai/gpt-6.1-terra', reasoning_effort: 'high' },
        subagent: { model: 'bailian/deepseek-v4.1-flash', reasoning_effort: 'none' },
        contract_review: { model: 'bailian/deepseek-v4.1-flash', reasoning_effort: 'none' },
        supervisor: { model: 'openai/gpt-6.1-terra', reasoning_effort: 'low' },
        summary: { model: 'bailian/deepseek-v4.1-flash', reasoning_effort: 'none' },
      },
      stages: {},
    };

    let latestCfg: ModelConfig = initial;
    function TrackedRolesHarness() {
      const [cfg, setCfg] = useState<ModelConfig>(initial);
      latestCfg = cfg;
      return (
        <RolesTab
          providers={providers}
          modelConfig={cfg}
          onChangeModelConfig={setCfg}
          onOpenStageOverrides={() => {}}
        />
      );
    }

    const { container } = render(<TrackedRolesHarness />);

    expect(screen.getByText('默认 fallback 模型')).toBeInTheDocument();
    expect(screen.queryByText('默认兜底模型')).toBeNull();
    expect(screen.queryByRole('button', { name: '恢复沿用主编码' })).toBeNull();

    const rowOf = (role: string) => container.querySelector(`[data-role="${role}"]`) as HTMLElement;
    const selectsOf = (role: string) =>
      Array.from(rowOf(role).querySelectorAll('select')) as HTMLSelectElement[];
    const buttonOf = (role: string) => rowOf(role).querySelector('button') as HTMLButtonElement | null;

    // Subagent button uses 同主编码 and restores live inheritance from coder
    const subagentBtn = buttonOf('subagent')!;
    expect(subagentBtn.textContent?.trim()).toBe('同主编码');
    fireEvent.click(subagentBtn);
    expect(rowOf('subagent').textContent).toContain('沿用主编码配置：openai/gpt-6.1-terra · high');
    expect(buttonOf('subagent')?.textContent?.trim()).toBe('单独指定模型');
    expect(latestCfg.roles?.subagent).toBeUndefined();

    // Default fallback row switches into live inheritance on click, and re-expanding keeps 同主编码 clickable
    const defaultBtn = buttonOf('default')!;
    expect(defaultBtn.textContent?.trim()).toBe('同主编码');
    expect(defaultBtn).not.toBeDisabled();
    fireEvent.click(defaultBtn);
    expect(rowOf('default').textContent).toContain('沿用主编码配置：openai/gpt-6.1-terra · high');
    expect(buttonOf('default')?.textContent?.trim()).toBe('单独指定模型');
    expect(latestCfg.default).toEqual({ model: 'openai/gpt-6.1-terra', reasoning_effort: 'high' });

    // Expanding default via 单独指定模型 keeps 同主编码 clickable even when values match coder
    fireEvent.click(buttonOf('default')!);
    expect(selectsOf('default').map((s) => s.value)).toEqual(['openai/gpt-6.1-terra', 'high']);
    expect(buttonOf('default')?.textContent?.trim()).toBe('同主编码');
    expect(buttonOf('default')).not.toBeDisabled();
    fireEvent.click(buttonOf('default')!);
    expect(rowOf('default').textContent).toContain('沿用主编码配置：openai/gpt-6.1-terra · high');

    // Updating coder live-updates both subagent and inherited default
    fireEvent.change(selectsOf('coder')[0], { target: { value: 'openai/gpt-6.2-sol' } });
    expect(rowOf('subagent').textContent).toContain('沿用主编码配置：openai/gpt-6.2-sol · high');
    expect(rowOf('default').textContent).toContain('沿用主编码配置：openai/gpt-6.2-sol · high');
    expect(latestCfg.default).toEqual({ model: 'openai/gpt-6.2-sol', reasoning_effort: 'high' });

    // Contract review and supervisor switch into live inheritance from planner on click
    for (const role of ['contract_review', 'supervisor'] as const) {
      const btn = buttonOf(role)!;
      expect(btn.textContent?.trim()).toBe('同架构规划');
      expect(btn).not.toBeDisabled();
      fireEvent.click(btn);
      expect(rowOf(role).textContent).toContain('沿用架构规划配置：openai/gpt-6.2-sol · high');
      expect(buttonOf(role)?.textContent?.trim()).toBe('单独指定模型');
      expect(latestCfg.roles?.[role]).toBeUndefined();

      // Re-expanding keeps 同架构规划 clickable even when values already match planner
      fireEvent.click(buttonOf(role)!);
      expect(selectsOf(role).map((s) => s.value)).toEqual(['openai/gpt-6.2-sol', 'high']);
      expect(buttonOf(role)?.textContent?.trim()).toBe('同架构规划');
      expect(buttonOf(role)).not.toBeDisabled();
      fireEvent.click(buttonOf(role)!);
      expect(rowOf(role).textContent).toContain('沿用架构规划配置：openai/gpt-6.2-sol · high');
    }

    // Updating planner live-updates both contract_review and supervisor
    fireEvent.change(selectsOf('planner')[1], { target: { value: 'medium' } });
    expect(rowOf('contract_review').textContent).toContain('沿用架构规划配置：openai/gpt-6.2-sol · medium');
    expect(rowOf('supervisor').textContent).toContain('沿用架构规划配置：openai/gpt-6.2-sol · medium');

    // Summary row has no quick-sync button
    expect(buttonOf('summary')).toBeNull();
  });

  it('defaults subagent, default, contract_review, and supervisor to inherited mode for packaged config shape', () => {
    const packagedShape: ModelConfig = {
      default: { model: 'bailian/deepseek-v4.1-flash', reasoning_effort: 'none' },
      roles: {
        planner: { model: 'bailian/deepseek-v4.1-flash', reasoning_effort: 'none' },
        coder: { model: 'bailian/deepseek-v4.1-flash', reasoning_effort: 'none' },
        summary: { model: 'bailian/deepseek-v4.1-flash', reasoning_effort: 'none' },
      },
      stages: {},
    };

    const { container } = render(<RolesHarness initial={packagedShape} />);
    const rowOf = (role: string) => container.querySelector(`[data-role="${role}"]`) as HTMLElement;
    const buttonOf = (role: string) => rowOf(role).querySelector('button') as HTMLButtonElement | null;

    expect(rowOf('subagent').textContent).toContain('沿用主编码配置：bailian/deepseek-v4.1-flash · none');
    expect(rowOf('default').textContent).toContain('沿用主编码配置：bailian/deepseek-v4.1-flash · none');
    expect(rowOf('contract_review').textContent).toContain('沿用架构规划配置：bailian/deepseek-v4.1-flash · none');
    expect(rowOf('supervisor').textContent).toContain('沿用架构规划配置：bailian/deepseek-v4.1-flash · none');
    for (const role of ['subagent', 'default', 'contract_review', 'supervisor'] as const) {
      expect(buttonOf(role)?.textContent?.trim()).toBe('单独指定模型');
    }
  });
});

describe('SupervisorView split console layout and context rail interactions', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  const desktopCaps: Capabilities = {
    view_runs: true,
    rework_run: true,
    view_artifacts: true,
    view_messages: true,
    create_run: true,
    cancel_run: true,
    chat_supervisor: true,
    configure_providers: true,
    configure_roles: true,
    configure_billing: true,
    configure_environment: true,
    local_folder_picker: true,
    open_workspace: true,
    open_artifacts: true,
    open_data_dir: true,
    wiki_contribute: true,
    remote_monitor_control: true,
    app_updates: true,
  };

  function SupervisorHarness({
    run,
    capabilities = desktopCaps,
    onSend = async () => {},
    onBackToWorkbench = () => {},
    onPrefillRework = () => {},
    onLocateNode = () => {},
    onOpenArtifact = () => {},
    onOpenModelSettings,
  }: {
    run: RunDetail;
    capabilities?: Capabilities;
    onSend?: (content: string, images?: PendingChatImage[]) => Promise<boolean | void>;
    onBackToWorkbench?: () => void;
    onPrefillRework?: (instructions: string, targetTask: WorkbenchTask | null) => void;
    onLocateNode?: (taskId: string) => void;
    onOpenArtifact?: (filename: string) => void;
    onOpenModelSettings?: () => void;
  }) {
    const [draft, setDraft] = useState('');
    const [attachedNodeId, setAttachedNodeId] = useState<string | null>(null);
    return (
      <SupervisorView
        run={run}
        capabilities={capabilities}
        draftText={draft}
        onChangeDraftText={setDraft}
        attachedNodeId={attachedNodeId}
        onChangeAttachedNodeId={setAttachedNodeId}
        sending={false}
        onSend={onSend}
        onBackToWorkbench={onBackToWorkbench}
        onPrefillRework={onPrefillRework}
        onLocateNode={onLocateNode}
        onOpenArtifact={onOpenArtifact}
        onOpenModelSettings={onOpenModelSettings}
      />
    );
  }

  it('shows minimal pre-session notice and clean centered composer with no filler, then hides the notice bar once conversation starts', () => {
    const submittingRun: RunDetail = {
      id: 'run-submitting',
      project_name: 'test',
      status: 'submitting',
      messages: [],
      graph: [],
      stages: {},
    };

    const { container, rerender } = render(<SupervisorHarness run={submittingRun} />);

    expect(container.querySelector('[data-layout="centered-landing"]')).toBeInTheDocument();
    expect(screen.getByTestId('supervisor-context-strip')).toHaveTextContent(
      '已挂载项目上下文，在这里对话不会直接取消正在进行的任务。',
    );
    expect(
      screen.getByPlaceholderText('向 Supervisor 提问、排查编译或探针问题、起草返工指令，或解决本程序的 Bug…'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/还没有对话/)).toBeNull();
    expect(screen.queryByText(/supervisor · Supervisor/i)).toBeNull();
    expect(screen.queryByText(/会话用量计入项目预算/)).toBeNull();

    // Context rail shows compact 5-stage pipeline without prose filler
    const rail = screen.getByRole('complementary', { name: '项目上下文' });
    expect(within(rail).getByText('阶段管线')).toBeInTheDocument();
    expect(within(rail).getByText('1 环境准备')).toBeInTheDocument();
    expect(within(rail).getByText('5 交付验收')).toBeInTheDocument();

    // Once conversation starts (messages exist or Supervisor is busy), the gray notice strip disappears
    rerender(
      <SupervisorHarness
        run={{
          ...submittingRun,
          messages: [{ id: 'm1', role: 'user', state: 'completed', content: '查一下当前状态' }],
        }}
      />,
    );
    expect(screen.queryByTestId('supervisor-context-strip')).toBeNull();
    expect(container.querySelector('[data-layout="active-thread"]')).toBeInTheDocument();
  });

  it('cites nodes directly from context rail or upward popover, opens diagnostic reports, and renders parsed citations in active thread', async () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    const openArtifactSpy = vi.fn();
    const locateSpy = vi.fn();
    const reworkSpy = vi.fn();

    const activeRun: RunDetail = {
      id: 'run-active',
      project_name: 'create-addon',
      status: 'running',
      request: { source_minecraft: '1.21.1', target_minecraft: '26.1' },
      workspace: { branch: 'port/26.1' },
      model_policy: {
        default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
        roles: { supervisor: { model: 'openai/gpt-5.4', reasoning_effort: 'high' } },
        stages: {},
      },
      graph: [
        {
          id: 'task-mixin',
          stage_id: 'coder',
          label: 'PlayerAttackMixin',
          state: 'blocked',
          detail: 'mixin signature mismatch',
          error_code: 'mixin_target_mismatch',
          artifacts: [{ name: 'mixin-target-check.json', path: 'artifacts/mixin-target-check.json' }],
          paths: [],
          dependencies: [],
        },
        {
          id: 'task-build',
          stage_id: 'target_build',
          label: 'Gradle Compile',
          state: 'running',
          detail: 'compiling',
          artifacts: [],
          paths: [],
          dependencies: ['task-mixin'],
        },
      ],
      delivery: {
        gates: [
          {
            id: 'manifest_alignment',
            index: 1,
            status: 'passed',
            artifact: 'manifest-alignment-report.json',
            available: true,
          },
        ],
        mixin_check_available: true,
      },
      messages: [
        {
          id: 'm1',
          role: 'user',
          state: 'completed',
          created: 1700000000,
          content: '[Node: PlayerAttackMixin (task-mixin)]\n为什么这个 Mixin 阻塞了？',
        },
        {
          id: 'm2',
          role: 'supervisor',
          state: 'completed',
          created: 1700000010,
          content: '检查 mixin-target-check.json 后确认 PlayerAttackMixin 目标方法签名已变更。',
        },
      ],
    };

    const { container } = render(
      <SupervisorHarness
        run={activeRun}
        onSend={sendSpy}
        onOpenArtifact={openArtifactSpy}
        onLocateNode={locateSpy}
        onPrefillRework={reworkSpy}
      />,
    );

    const activeThread = container.querySelector('[data-layout="active-thread"]') as HTMLElement;
    expect(activeThread).toBeInTheDocument();
    expect(screen.queryByTestId('supervisor-context-strip')).toBeNull();
    expect(within(activeThread).getByText('PlayerAttackMixin (task-mixin)')).toBeInTheDocument();
    expect(within(activeThread).getByText('为什么这个 Mixin 阻塞了？')).toBeInTheDocument();

    // Context rail opens diagnostic report in place
    const rail = screen.getByRole('complementary', { name: '项目上下文' });
    fireEvent.click(within(rail).getByRole('button', { name: '查看报告 manifest-alignment-report.json' }));
    expect(openArtifactSpy).toHaveBeenCalledWith('manifest-alignment-report.json');

    // Clicking a node in the context rail attaches it to the composer
    fireEvent.click(within(rail).getByRole('button', { name: /PlayerAttackMixin/ }));
    expect(within(rail).getByText('已引用')).toBeInTheDocument();

    // Pressing Ctrl+Enter submits with the attached node prefix
    const textarea = screen.getByPlaceholderText(/向 Supervisor 提问/);
    fireEvent.change(textarea, { target: { value: '请给出替换事件方案' } });
    fireEvent.keyDown(textarea, { key: 'Enter', ctrlKey: true });
    await waitFor(() => {
      expect(sendSpy).toHaveBeenCalledWith('[Node: PlayerAttackMixin (task-mixin)]\n请给出替换事件方案');
    });

    // Upward popover opens, lists tasks, and closes on Escape
    const attachTrigger = screen.getByRole('button', { name: '引用节点' });
    fireEvent.click(attachTrigger);
    expect(attachTrigger).toHaveAttribute('aria-expanded', 'true');
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(attachTrigger).toHaveAttribute('aria-expanded', 'false');

    // Assistant actions trigger rework & locate callbacks
    fireEvent.click(screen.getByRole('button', { name: '在操作台定位节点' }));
    expect(locateSpy).toHaveBeenCalledWith('task-mixin');
    fireEvent.click(screen.getByRole('button', { name: '将此建议填入返工' }));
    expect(reworkSpy).toHaveBeenCalledTimes(1);
  });

  it('hides composer in remote read-only mode and toggles desktop context rail cleanly', () => {
    const readonlyRun: RunDetail = {
      id: 'run-ro',
      project_name: 'remote-mod',
      status: 'running',
      messages: [],
      graph: [],
    };
    const readonlyCaps: Capabilities = {
      ...desktopCaps,
      chat_supervisor: false,
      rework_run: false,
    };

    render(<SupervisorHarness run={readonlyRun} capabilities={readonlyCaps} />);

    expect(screen.queryByPlaceholderText(/向 Supervisor 提问/)).toBeNull();
    expect(screen.getByText('暂无历史对话记录。')).toBeInTheDocument();

    const toggleBtn = screen.getByRole('button', { name: '展开或收起上下文栏' });
    expect(screen.getByRole('complementary', { name: '项目上下文' })).toBeInTheDocument();
    fireEvent.click(toggleBtn);
    expect(screen.queryByRole('complementary', { name: '项目上下文' })).toBeNull();
  });

  it('imports images via file picker and paste, supports image-only sending, renders attachments, and rejects invalid file types', async () => {
    clearChatAttachmentPreviewCache();
    const sendSpy = vi.fn().mockResolvedValue(true);
    const pngBase64 =
      'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=';
    const pngBytes = Uint8Array.from(atob(pngBase64), (ch) => ch.charCodeAt(0));
    const pngFile = new File([pngBytes], 'hud-glitch.png', { type: 'image/png' });
    const badFile = new File(['not-an-image'], 'notes.txt', { type: 'text/plain' });

    const getAttachmentSpy = vi.spyOn(api, 'getChatAttachment').mockResolvedValue({
      id: 'a'.repeat(32),
      name: 'hud-glitch.png',
      mime_type: 'image/png',
      size_bytes: pngBytes.length,
      data_url: `data:image/png;base64,${pngBase64}`,
    });

    const activeRun: RunDetail = {
      id: 'run-img',
      project_name: 'visual-mod',
      status: 'running',
      model_policy: {
        default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
        roles: {},
        stages: {},
      },
      graph: [],
      messages: [],
    };

    const { rerender } = render(<SupervisorHarness run={activeRun} onSend={sendSpy} />);

    // Import button is always enabled by default (no per-model multimodal toggle required)
    expect(screen.getByRole('button', { name: '导入图片' })).toBeEnabled();
    const fileInput = screen.getByTestId('supervisor-image-input') as HTMLInputElement;

    // Unsupported file type surfaces inline feedback
    fireEvent.change(fileInput, { target: { files: [badFile] } });
    await waitFor(() => {
      expect(screen.getByText('仅支持导入 PNG、JPEG、WebP 或 GIF 格式的图片。')).toBeInTheDocument();
    });

    // Valid PNG file adds thumbnail preview and enables image-only send
    fireEvent.change(fileInput, { target: { files: [pngFile] } });
    await waitFor(() => {
      expect(screen.getByTestId('supervisor-pending-images')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: '图片 (1)' })).toBeInTheDocument();
    });

    const sendBtn = screen.getByRole('button', { name: '发送' });
    expect(sendBtn).toBeEnabled();
    fireEvent.click(sendBtn);

    await waitFor(() => {
      expect(sendSpy).toHaveBeenCalledTimes(1);
    });
    const [sentText, sentImages] = sendSpy.mock.calls[0];
    expect(sentText).toBe('');
    expect(sentImages).toHaveLength(1);
    expect(sentImages[0].name).toBe('hud-glitch.png');
    expect(sentImages[0].mime_type).toBe('image/png');
    expect(sentImages[0].data_base64).toBe(pngBase64);

    // Rerender with persisted message attachment in active thread -> fetches & previews image
    rerender(
      <SupervisorHarness
        run={{
          ...activeRun,
          messages: [
            {
              id: 'm-img',
              role: 'user',
              state: 'completed',
              created: 1700000100,
              content: '请看按钮错位',
              attachments: [
                {
                  id: 'a'.repeat(32),
                  name: 'hud-glitch.png',
                  mime_type: 'image/png',
                  size_bytes: pngBytes.length,
                },
              ],
            },
          ],
        }}
        onSend={sendSpy}
      />,
    );

    await waitFor(() => {
      expect(getAttachmentSpy).toHaveBeenCalledWith('run-img', 'a'.repeat(32));
      expect(screen.getByRole('button', { name: '放大查看图片 hud-glitch.png' })).toBeInTheDocument();
    });

    // Clicking attachment opens lightbox dialog; Escape closes it
    fireEvent.click(screen.getByRole('button', { name: '放大查看图片 hud-glitch.png' }));
    expect(screen.getByRole('dialog', { name: 'hud-glitch.png' })).toBeInTheDocument();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog', { name: 'hud-glitch.png' })).toBeNull();
  });

  it('pops a prominent red bubble inside the conversation list when the selected model does not support images and links to Settings', () => {
    clearChatAttachmentPreviewCache();
    seedChatAttachmentPreview(
      'run-mm-fail',
      'b'.repeat(32),
      'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=',
    );
    const openSettingsSpy = vi.fn();
    const runWithMultimodalFailure: RunDetail = {
      id: 'run-mm-fail',
      project_name: 'hud-mod',
      status: 'running',
      model_policy: {
        default: { model: 'bailian/deepseek-text-only', reasoning_effort: 'high' },
        roles: { supervisor: { model: 'bailian/deepseek-text-only', reasoning_effort: 'high' } },
        stages: {},
      },
      graph: [],
      messages: [
        {
          id: 'm1',
          role: 'user',
          state: 'failed',
          created: 1700000200,
          content: '看一下这张报错截图',
          attachments: [
            {
              id: 'b'.repeat(32),
              name: 'crash.png',
              mime_type: 'image/png',
              size_bytes: 120,
            },
          ],
        },
        {
          id: 'm1.reply',
          role: 'supervisor',
          state: 'failed',
          created: 1700000202,
          content: 'LLM HTTP 400: unknown variant `image_url`, expected `text`',
          error_code: 'multimodal_unsupported',
          error_model: 'bailian/deepseek-text-only',
        },
      ],
    };

    const { rerender } = render(
      <SupervisorHarness
        run={runWithMultimodalFailure}
        onOpenModelSettings={openSettingsSpy}
      />,
    );

    const alertBubble = screen.getByTestId('supervisor-multimodal-alert');
    expect(alertBubble).toHaveAttribute('role', 'alert');
    expect(alertBubble.className).toContain('bg-banner-error-bg');
    expect(alertBubble.className).toContain('border-banner-error-border');
    expect(within(alertBubble).getByText('当前模型不支持图片 / 多模态能力')).toBeInTheDocument();
    expect(
      within(alertBubble).getByText(/bailian\/deepseek-text-only/),
    ).toBeInTheDocument();
    expect(
      within(alertBubble).getByText(/设置中心/),
    ).toBeInTheDocument();
    // Rework button must NOT appear on error alert bubbles
    expect(screen.queryByRole('button', { name: '将此建议填入返工' })).toBeNull();

    fireEvent.click(
      within(alertBubble).getByRole('button', { name: '前往设置选择支持图片的模型' }),
    );
    expect(openSettingsSpy).toHaveBeenCalledTimes(1);

    // Remote read-only mode keeps the prominent red bubble visible but hides the Settings CTA
    rerender(
      <SupervisorHarness
        run={runWithMultimodalFailure}
        capabilities={{ ...desktopCaps, chat_supervisor: false, configure_roles: false }}
        onOpenModelSettings={openSettingsSpy}
      />,
    );
    const remoteBubble = screen.getByTestId('supervisor-multimodal-alert');
    expect(remoteBubble).toBeInTheDocument();
    expect(within(remoteBubble).queryByRole('button', { name: '前往设置选择支持图片的模型' })).toBeNull();
  });
});

describe('Launchpad instant jump and Workbench transient Stage 0 (Node 0)', () => {
  const fullCaps: Capabilities = {
    view_runs: true,
    rework_run: true,
    view_artifacts: true,
    view_messages: true,
    create_run: true,
    cancel_run: true,
    chat_supervisor: true,
    configure_providers: true,
    configure_roles: true,
    configure_billing: true,
    configure_environment: true,
    local_folder_picker: true,
    open_workspace: true,
    open_artifacts: true,
    open_data_dir: true,
    wiki_contribute: true,
    remote_monitor_control: true,
    app_updates: true,
  };

  it('distinguishes active task pulses from run launch, completion and interruption', () => {
    const { container, rerender } = render(<StatusMark state="running" />);
    expect(container.querySelector('.status-dot-running.bg-patina')).toBeTruthy();
    rerender(<StatusMark state="launching" />);
    expect(container.querySelector('.status-dot-running')).toBeTruthy();
    rerender(<StatusMark state="launching" run />);
    expect(container.querySelector('.status-dot-running')).toBeNull();
    expect(container.querySelector('.bg-brass')).toBeTruthy();
    rerender(<StatusMark state="pending" />);
    expect(container.querySelector('.border-ink-muted.bg-transparent')).toBeTruthy();
    rerender(<StatusMark state="interrupted" run />);
    expect(container.querySelector('.bg-oxide')).toBeTruthy();
    for (const state of ['waiting', 'queued', 'blocked', 'cancelled', 'recovery_required']) {
      expect(toneFor(state)).toBe('brass');
    }
  });

  it('isolates invocation history, opens true results and follows a fault to its task', async () => {
    const event = {
      id: 'sup-7', request_id: 'source-other', agent: 'supervisor', state: 'succeeded',
      target_task_id: 'environment', target_stage_id: 'environment', decision_action: 'escalate',
      summary: 'Review the build', created_at: 100, updated_at: 103, duration_seconds: 3,
    };
    const run: RunDetail = {
      id: 'demo', status: 'running',
      graph: [
        { id: 'source', stage_id: 'source', label: 'Source', state: 'completed' },
        { id: 'environment', stage_id: 'environment', label: 'Environment', state: 'waiting' },
      ],
      live_events: [event, { id: 'loose', agent: 'supervisor', state: 'queued', request_id: 'source-extra' }],
    };
    const getDetail = vi.spyOn(api, 'getInvocationDetail').mockResolvedValue({
      ...event, trigger_kind: 'branch_fault',
      decision: { action: 'escalate', reason: 'Build needs review', target_ticket_id: null, target_ticket_ids: [] },
      trigger_error: { error_type: 'BuildError', error_code: 'BUILD', message: 'Build failed', log_excerpt: 'log tail' },
      invocation_error: null, input_preview: 'safe input', output_preview: 'safe output',
    });
    const ask = vi.fn();
    const rework = vi.fn();
    const noop = () => {};
    render(<WorkbenchView run={run} billing={null} capabilities={fullCaps} sseStatus="connected"
      lastSyncedAt={null} focusedTaskId={null} onClearFocusedTask={noop} onRefresh={noop}
      onOpenWorkspace={noop} onOpenArtifacts={noop} onOpenArtifactViewer={noop} onOpenRework={rework}
      onContributeWiki={noop} onOpenCancel={noop} onOpenSupervisor={ask} />);
    const source = screen.getByRole('button', { name: /Source/ });
    const waiting = screen.getByRole('button', { name: /Environment/ });
    expect(within(waiting).getByText(zhLocale.status.waiting)).toHaveClass('text-brass');
    expect(source.querySelector('svg.text-patina')).toBeTruthy();
    expect(source.querySelector('.status-dot-running')).toBeNull();
    fireEvent.click(source);
    expect(screen.getByText(zhLocale.inspector.noEvents)).toBeInTheDocument();
    expect(screen.queryByText(event.summary)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '查看本实例全部 2 条调用' }));
    expect(screen.getByText(zhLocale.invocations.all)).toBeInTheDocument();
    const queued = screen.getByRole('button', { name: /source-extra/ });
    expect(queued).toHaveClass('border-brass-rule');
    expect(queued.querySelector('.status-dot-running')).toBeNull();
    fireEvent.click(screen.getByText(zhLocale.invocations.onlyTask));
    expect(screen.getByText(zhLocale.inspector.noEvents)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '查看本实例全部 2 条调用' }));
    const row = screen.getByRole('button', { name: /Review the build/ });
    expect(row.querySelector('.status-dot-running')).toBeNull();
    expect(row.querySelector('svg.text-patina')).toBeTruthy();
    fireEvent.click(row);
    expect(await screen.findByText('Build needs review')).toBeInTheDocument();
    expect(getDetail).toHaveBeenCalledWith('demo', 'sup-7');
    expect(screen.getByText('Build failed')).toBeInTheDocument();
    fireEvent.click(screen.getByText(zhLocale.invocations.input));
    expect(screen.getByText('safe input')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: /environment →/ }));
    expect(screen.queryByText(zhLocale.invocations.all)).toBeNull();
    expect(screen.queryByText('source-extra')).toBeNull();
    fireEvent.click(screen.getByText(event.summary));
    fireEvent.click(await screen.findByText(zhLocale.invocations.ask));
    expect(ask).toHaveBeenCalledWith(expect.objectContaining({ id: 'environment' }));
    fireEvent.click(screen.getByText(event.summary));
    fireEvent.click(within(await screen.findByRole('dialog')).getByText(zhLocale.inspector.submitTargetedRework));
    expect(rework).toHaveBeenCalledWith(expect.objectContaining({ id: 'environment' }));
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('submits createRun with async_submit=true and hands off an optimistic Stage 0 RunDetail immediately', async () => {
    const createRunSpy = vi.spyOn(api, 'createRun').mockResolvedValue({
      id: 'desktop-00112233445566778899aabbccddeeff',
      project_name: 'test',
      status: 'preparing',
    });
    const onRunCreated = vi.fn();
    const draft = {
      ...createInitialLaunchpadDraft('git_worktree'),
      sourceMode: 'remote' as const,
      sourceRepository: 'https://github.com/example/test-mod',
      projectName: 'test',
      sourceMinecraft: '1.20.1',
      targetMinecraft: '26.1.2',
    };
    const bootstrap: BootstrapResponse = {
      mode: 'desktop',
      auth_state: 'authenticated',
      capabilities: fullCaps,
      app_version: '2.0.0',
      workflow_version: 1,
      environment: { ready: true, checks: [] },
      model_config: {
        default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
        roles: {},
        stages: {},
      },
      recent_runs: [],
    };

    render(
      <LaunchpadView
        bootstrap={bootstrap}
        capabilities={fullCaps}
        draft={draft}
        onUpdateDraft={() => {}}
        onRunCreated={onRunCreated}
        onNotify={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '创建项目并进入操作台' }));

    await waitFor(() => {
      expect(createRunSpy).toHaveBeenCalledTimes(1);
    });
    expect(createRunSpy.mock.calls[0][0].async_submit).toBe(true);
    expect(onRunCreated).toHaveBeenCalledTimes(1);
    const [createdId, seededRun] = onRunCreated.mock.calls[0];
    expect(createdId).toBe('desktop-00112233445566778899aabbccddeeff');
    expect(seededRun.project_name).toBe('test');
    expect(seededRun.bootstrap?.active).toBe(true);
  });

  it('displays Stage 0 (0 环境初始化) with live Git output before Stage 1, then dismisses Node 0 automatically when Stage 1 tasks start', () => {
    const stage0Run: RunDetail = {
      id: 'desktop-00112233445566778899aabbccddeeff',
      project_name: 'test',
      status: 'submitting',
      request: {
        source_minecraft: '1.20.1',
        target_minecraft: '26.1.2',
        source_loader: 'forge',
        target_loader: 'neoforge',
        validation_scope: 'full',
      },
      stages: {},
      graph: [],
      messages: [],
      bootstrap: {
        active: true,
        phase: 'submitting',
        revision: 3,
        current_step: 'git_store',
        error: null,
        steps: [
          { id: 'validate', state: 'completed', detail: '参数校验通过', updated_at: 1700000001 },
          { id: 'workspace', state: 'completed', detail: '已确认远程 Git 仓库源', updated_at: 1700000002 },
          { id: 'artifacts', state: 'completed', detail: '已封存初始规则载荷', updated_at: 1700000003 },
          {
            id: 'git_store',
            state: 'running',
            detail: '正在初始化 Dispatcher SDK 内部 Git 裸仓库 (git init --bare repo.git)…',
            updated_at: 1700000004,
          },
          { id: 'driver', state: 'pending', detail: null, updated_at: null },
        ],
        logs: [
          {
            seq: 1,
            step: 'validate',
            level: 'success',
            text: '已校验迁移参数并分配隔离实例：1.20.1 (forge) → 26.1.2 (neoforge)',
            timestamp: 1700000001,
          },
          {
            seq: 2,
            step: 'git_store',
            level: 'info',
            text: '正在初始化 Dispatcher SDK 内部 Git 裸仓库 (git init --bare repo.git) 与状态库…',
            timestamp: 1700000004,
          },
        ],
      },
    };

    const noop = () => {};
    const { rerender } = render(
      <WorkbenchView
        run={stage0Run}
        billing={null}
        capabilities={fullCaps}
        sseStatus="connected"
        lastSyncedAt={1700000004}
        focusedTaskId={null}
        onClearFocusedTask={noop}
        onRefresh={noop}
        onOpenWorkspace={noop}
        onOpenArtifacts={noop}
        onOpenArtifactViewer={noop}
        onOpenRework={noop}
        onContributeWiki={noop}
        onOpenCancel={noop}
        onOpenSupervisor={noop}
      />,
    );

    const railNav = screen.getByRole('navigation', { name: '迁移阶段轨道' });
    const railButtons = within(railNav).getAllByRole('button');
    expect(railButtons[0].textContent).toContain('0 环境初始化');
    expect(railButtons[1].textContent).toContain('1 环境准备');

    const consoleBox = screen.getByTestId('node0-bootstrap-console');
    expect(consoleBox.textContent).toContain('git init --bare repo.git');

    // Now simulate Stage 0 completing and Stage 1 task arriving via SSE
    const stage1Run: RunDetail = {
      ...stage0Run,
      status: 'running',
      bootstrap: null,
      graph: [
        {
          id: 'root/env_prepare',
          stage_id: 'env_prepare',
          label: '准备目标构建环境',
          objective: '检出源码并锁死目标 NeoForge MDK 构建环境',
          state: 'running',
          dependencies: [],
          attempt_count: 1,
          detail: '正在拉取并校验目标构建依赖…',
          paths: [],
          artifacts: [],
        },
      ],
    };

    rerender(
      <WorkbenchView
        run={stage1Run}
        billing={null}
        capabilities={fullCaps}
        sseStatus="connected"
        lastSyncedAt={1700000010}
        focusedTaskId={null}
        onClearFocusedTask={noop}
        onRefresh={noop}
        onOpenWorkspace={noop}
        onOpenArtifacts={noop}
        onOpenArtifactViewer={noop}
        onOpenRework={noop}
        onContributeWiki={noop}
        onOpenCancel={noop}
        onOpenSupervisor={noop}
      />,
    );

    // Stage 0 ("0 环境初始化") and Node 0 console must completely disappear, and Stage 1 ("1 环境准备") is active!
    expect(within(railNav).queryByText('0 环境初始化')).toBeNull();
    expect(screen.queryByTestId('node0-bootstrap-console')).toBeNull();
    expect(screen.getAllByText('准备目标构建环境').length).toBeGreaterThan(0);
  });
});

describe('DeliveryView unified warning box and post-delivery Supervisor multi-thread workflow', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  const fullCaps: Capabilities = {
    view_runs: true,
    rework_run: true,
    view_artifacts: true,
    view_messages: true,
    create_run: true,
    cancel_run: true,
    chat_supervisor: true,
    configure_providers: true,
    configure_roles: true,
    configure_billing: true,
    configure_environment: true,
    local_folder_picker: true,
    open_workspace: true,
    open_artifacts: true,
    open_data_dir: true,
    wiki_contribute: true,
    remote_monitor_control: true,
    app_updates: true,
  };

  it('renders a single unified brass warning box with uncovered scope list and one rework CTA button (no AI checklist)', () => {
    const startIssueReworkSpy = vi.fn();
    const succeededRun: RunDetail = {
      id: 'run-deliv-1',
      project_name: 'botania-foundry',
      status: 'succeeded',
      delivery: {
        validation_scope: 'full',
        passed_gates: 3,
        total_gates: 3,
        all_hard_gates_passed: true,
        gates: [
          {
            id: 'manifest_alignment',
            index: 1,
            artifact: 'manifest-alignment-report.json',
            available: true,
            status: 'passed',
            summary: 'ok',
          },
        ],
        jars: [],
        pending_verification: [
          'custom_gameplay_semantics',
          'gui_visual_layout_and_interaction',
          'multiplayer_and_edge_case_interactions',
          'probe:negative_control_faulty_fixture',
        ],
        diff_files: [],
      },
    };

    render(
      <DeliveryView
        run={succeededRun}
        capabilities={fullCaps}
        onOpenArtifact={() => {}}
        onOpenArtifactsFolder={() => {}}
        onStartIssueRework={startIssueReworkSpy}
      />,
    );

    const warningBox = screen.getByRole('note');
    expect(within(warningBox).getByText('请先亲自进游戏测试')).toBeInTheDocument();
    expect(
      within(warningBox).getByText(
        '自动化探针无法替代真实游玩体验。为了社区生态，请勿分发未经自己测试的迁移后模组。',
      ),
    ).toBeInTheDocument();
    expect(within(warningBox).getByText('以下内容不在自动化探针覆盖范围内：')).toBeInTheDocument();
    expect(within(warningBox).getByText('自定义核心玩法与交互语义')).toBeInTheDocument();
    expect(within(warningBox).getByText('GUI 界面排版与渲染表现')).toBeInTheDocument();
    expect(within(warningBox).getByText('多人联机与边界场景')).toBeInTheDocument();
    expect(within(warningBox).getByText('negative_control_faulty_fixture')).toBeInTheDocument();

    // Old AI checklist, honest-boundary phrasing, and confusing dual buttons are gone
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByText(/诚实边界/)).toBeNull();
    expect(screen.queryByText(/已自检/)).toBeNull();
    expect(screen.queryByText('在会话中复盘报告')).toBeNull();

    const reworkBtn = screen.getByRole('button', { name: '发现问题 / 开始返工' });
    fireEvent.click(reworkBtn);
    expect(startIssueReworkSpy).toHaveBeenCalledTimes(1);
  });

  it('keeps Supervisor composer enabled on succeeded and cancelled runs, supports creating threads, and locks abandoned runs', async () => {
    const sendSpy = vi.fn().mockResolvedValue(true);
    const succeededRun: RunDetail = {
      id: 'run-succeeded-chat',
      project_name: 'create-port',
      status: 'succeeded',
      messages: [
        {
          id: 'm1',
          role: 'user',
          state: 'completed',
          created: 1700000100,
          thread_id: 'default',
          content: '构建阶段为什么跳过了一个 mixin？',
        },
        {
          id: 'm1.reply',
          role: 'supervisor',
          state: 'completed',
          created: 1700000110,
          thread_id: 'default',
          content: '该 Mixin 已由事件监听器替代。',
        },
      ],
      graph: [],
    };

    function MultiThreadHarness({ run }: { run: RunDetail }) {
      const [activeThreadId, setActiveThreadId] = useState<string>('default');
      const [draftThreadIds, setDraftThreadIds] = useState<string[]>([]);
      const [drafts, setDrafts] = useState<Record<string, string>>({});
      const [attached, setAttached] = useState<string | null>(null);

      return (
        <SupervisorView
          run={run}
          capabilities={fullCaps}
          activeThreadId={activeThreadId}
          draftThreadIds={draftThreadIds}
          onSelectThread={setActiveThreadId}
          onNewThread={() => {
            const nextId = 't-issue-new';
            setDraftThreadIds((prev) => (prev.includes(nextId) ? prev : [...prev, nextId]));
            setActiveThreadId(nextId);
          }}
          draftText={drafts[activeThreadId] || ''}
          onChangeDraftText={(txt) => setDrafts((prev) => ({ ...prev, [activeThreadId]: txt }))}
          attachedNodeId={attached}
          onChangeAttachedNodeId={setAttached}
          sending={false}
          onSend={sendSpy}
          onBackToWorkbench={() => {}}
          onPrefillRework={() => {}}
          onLocateNode={() => {}}
          onOpenArtifact={() => {}}
        />
      );
    }

    const { container, rerender } = render(<MultiThreadHarness run={succeededRun} />);

    // Succeeded run allows chatting in the existing thread
    const textarea = screen.getByPlaceholderText(/向 Supervisor 提问/);
    expect(textarea).not.toBeDisabled();
    expect(screen.getByText('构建阶段为什么跳过了一个 mixin？')).toBeInTheDocument();

    // Start a brand-new Supervisor conversation thread
    fireEvent.click(screen.getByRole('button', { name: '新建对话' }));
    expect(container.querySelector('[data-layout="centered-landing"]')).toBeInTheDocument();
    expect(screen.getByTestId('supervisor-context-strip')).toHaveTextContent(
      '已挂载交付产物与工作区上下文；描述游戏内发现的问题，可由 Supervisor 定位并起草返工。',
    );
    expect(screen.queryByText('该 Mixin 已由事件监听器替代。')).toBeNull();

    // Right rail shows both threads so history remains accessible
    const rail = screen.getByRole('complementary', { name: '项目上下文' });
    expect(within(rail).getByText('对话记录')).toBeInTheDocument();
    expect(within(rail).getByText('新对话')).toBeInTheDocument();
    expect(within(rail).getByText('构建阶段为什么跳过了一个 mixin')).toBeInTheDocument();

    // Sending from the new thread forwards the new thread_id
    const newTextarea = screen.getByPlaceholderText(/向 Supervisor 提问/);
    fireEvent.change(newTextarea, { target: { value: '进游戏打开机器 GUI 崩溃了' } });
    fireEvent.keyDown(newTextarea, { key: 'Enter', ctrlKey: true });
    await waitFor(() => {
      expect(sendSpy).toHaveBeenCalledWith('进游戏打开机器 GUI 崩溃了', undefined, 't-issue-new');
    });

    // Switching back to the previous thread restores its messages
    fireEvent.click(within(rail).getByRole('button', { name: /构建阶段为什么跳过了一个 mixin/ }));
    expect(screen.getByText('该 Mixin 已由事件监听器替代。')).toBeInTheDocument();

    // Cancelled runs keep Supervisor chat enabled with paused context guidance
    rerender(
      <MultiThreadHarness
        run={{
          ...succeededRun,
          status: 'cancelled',
          messages: [],
        }}
      />,
    );
    expect(screen.getByTestId('supervisor-context-strip')).toHaveTextContent(
      zhLocale.supervisor.pausedContextBanner,
    );
    expect(screen.getByPlaceholderText(/向 Supervisor 提问/)).not.toBeDisabled();
    expect(screen.getByRole('button', { name: '新建对话' })).toBeEnabled();

    // Abandoned runs remain locked from new chat messages
    rerender(
      <MultiThreadHarness
        run={{
          ...succeededRun,
          status: 'abandoned',
          messages: [],
        }}
      />,
    );
    expect(screen.getByText('实例已结束，暂无对话记录。')).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/向 Supervisor 提问/)).toBeDisabled();
  });

  it('hides resume-only option in ReworkModal for succeeded runs', () => {
    const succeededRun: RunDetail = {
      id: 'run-rework-modal',
      status: 'succeeded',
      unblock_action: {
        can_unblock: true,
        block_kind: 'post_delivery_rework',
        recommended_targets: ['root/coder[__integrate__]'],
        available_targets: [
          {
            ticket_id: 'root/coder[__integrate__]',
            role: 'coder',
            display: 'coder[__integrate__]',
            label: '集成编码任务',
            reworkable: true,
            state: 'settled',
          },
        ],
      },
    };
    render(
      <ReworkModal
        open
        onOpenChange={() => {}}
        run={succeededRun}
        initialTargetIds={[]}
        initialInstructions="修复 GUI 问题"
        onSubmitted={() => {}}
        onNotify={() => {}}
      />,
    );
    expect(screen.queryByText(/仅恢复执行/)).toBeNull();
    expect(screen.getByText('集成编码任务')).toBeInTheDocument();
  });

  it('defaults ReworkModal to in-place resume for user_cancelled runs and supports selecting any workflow node', async () => {
    const submitSpy = vi.spyOn(api, 'submitRework').mockResolvedValue({ ok: true });
    const onSubmitted = vi.fn();
    const onNotify = vi.fn();

    const cancelledRun: RunDetail = {
      id: 'run-cancelled-1',
      status: 'cancelled',
      unblock_action: {
        can_unblock: true,
        block_kind: 'user_cancelled',
        block_reason: 'user_cancelled',
        recommended_targets: [],
        recommended_instructions: null,
        available_targets: [
          {
            ticket_id: 'root/source',
            role: 'source',
            display: 'source',
            label: '源码读取',
            reworkable: false,
            state: 'cancelled',
          },
          {
            ticket_id: 'root/coder[u1]',
            role: 'coder',
            instance_key: 'u1',
            display: 'coder[u1]',
            label: '代码编写 · coder[u1]',
            reworkable: true,
            state: 'settled',
          },
          {
            ticket_id: 'root/coder[u2]',
            role: 'coder',
            instance_key: 'u2',
            display: 'coder[u2]',
            label: '代码编写 · coder[u2]',
            reworkable: true,
            state: 'settled',
          },
        ],
      },
    };

    render(
      <ReworkModal
        open
        onOpenChange={() => {}}
        run={cancelledRun}
        initialTargetIds={[]}
        initialInstructions=""
        onSubmitted={onSubmitted}
        onNotify={onNotify}
      />,
    );

    // Defaults to in-place resume mode on user_cancelled runs
    expect(screen.getByRole('radio', { name: /原地继续执行/ })).toHaveAttribute('aria-checked', 'true');
    fireEvent.click(screen.getByRole('button', { name: '原地继续执行' }));
    await waitFor(() => {
      expect(submitSpy).toHaveBeenCalledWith(
        'run-cancelled-1',
        expect.objectContaining({
          resume_only: true,
          target_ticket_ids: undefined,
          instructions: undefined,
        }),
      );
    });

    submitSpy.mockClear();

    // Switching to targeted rework mode lists both stage-reset and reworkable agent nodes
    fireEvent.click(screen.getByRole('radio', { name: /定向返工/ }));
    expect(screen.getByText('源码读取')).toBeInTheDocument();
    expect(screen.getByText('代码编写 · coder[u1]')).toBeInTheDocument();
    expect(screen.getByText('代码编写 · coder[u2]')).toBeInTheDocument();
    // Never prefills "user_cancelled"
    expect((screen.getByLabelText('返工指令（可选）') as HTMLTextAreaElement).value).toBe('');

    // Selecting two reworkable coder targets keeps multi-selection
    fireEvent.click(screen.getByText('代码编写 · coder[u1]'));
    fireEvent.click(screen.getByText('代码编写 · coder[u2]'));
    // Selecting non-reworkable stage node switches cleanly to single-select stage reset
    fireEvent.click(screen.getByText('源码读取'));
    expect(screen.getByText(/已选阶段重置节点/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '重置节点并执行' }));
    await waitFor(() => {
      expect(submitSpy).toHaveBeenCalledWith(
        'run-cancelled-1',
        expect.objectContaining({
          resume_only: false,
          target_ticket_ids: ['root/source'],
        }),
      );
    });
    submitSpy.mockRestore();
  });

  it('shows bottom-right resume/pause and rework watermark buttons in WorkbenchView', () => {
    const onResumeRun = vi.fn();
    const onOpenCancel = vi.fn();
    const onOpenRework = vi.fn();
    const cancelledRun: RunDetail = {
      id: 'run-wb-cancel',
      project_name: 'DemoMod',
      status: 'cancelled',
      unblock_action: {
        can_unblock: true,
        block_kind: 'user_cancelled',
        available_targets: [
          {
            ticket_id: 'root/source',
            role: 'source',
            display: 'source',
            label: '源码读取',
            reworkable: false,
            state: 'cancelled',
          },
        ],
      },
      stages: {
        preparation: {
          label: '准备',
          state: 'cancelled',
          items: [
            {
              id: 'source',
              stage_id: 'source',
              label: 'source',
              state: 'cancelled',
              detail: '{"message": "user_cancelled", "type": "Cancelled"}',
            },
          ],
        },
      },
    };

    const { rerender } = render(
      <WorkbenchView
        run={cancelledRun}
        billing={null}
        capabilities={{ rework_run: true, cancel_run: true, view_messages: true, chat_supervisor: true }}
        sseStatus="connected"
        lastSyncedAt={null}
        focusedTaskId={null}
        onClearFocusedTask={() => {}}
        onRefresh={() => {}}
        onOpenWorkspace={() => {}}
        onOpenArtifacts={() => {}}
        onOpenArtifactViewer={() => {}}
        onOpenRework={onOpenRework}
        onResumeRun={onResumeRun}
        onContributeWiki={() => {}}
        onOpenCancel={onOpenCancel}
        onOpenSupervisor={() => {}}
      />,
    );

    const resumeBtn = screen.getByRole('button', { name: '继续' });
    const reworkBtn = screen.getByRole('button', { name: '提交返工请求' });
    expect(screen.getByText('任务已暂停（用户已停止）')).toBeInTheDocument();
    fireEvent.click(resumeBtn);
    expect(onResumeRun).toHaveBeenCalledTimes(1);
    fireEvent.click(reworkBtn);
    expect(onOpenRework).toHaveBeenCalledTimes(1);

    // Running state toggles the watermark button from 继续 to 暂停
    rerender(
      <WorkbenchView
        run={{
          ...cancelledRun,
          status: 'running',
          unblock_action: { can_unblock: false, block_kind: 'active', available_targets: [] },
        }}
        billing={null}
        capabilities={{ rework_run: true, cancel_run: true, view_messages: true, chat_supervisor: true }}
        sseStatus="connected"
        lastSyncedAt={null}
        focusedTaskId={null}
        onClearFocusedTask={() => {}}
        onRefresh={() => {}}
        onOpenWorkspace={() => {}}
        onOpenArtifacts={() => {}}
        onOpenArtifactViewer={() => {}}
        onOpenRework={onOpenRework}
        onResumeRun={onResumeRun}
        onContributeWiki={() => {}}
        onOpenCancel={onOpenCancel}
        onOpenSupervisor={() => {}}
      />,
    );
    const pauseBtn = screen.getByRole('button', { name: '暂停' });
    fireEvent.click(pauseBtn);
    expect(onOpenCancel).toHaveBeenCalledTimes(1);
  });

  it('never renders Pause on blocked, stale-running-parked, or budget-exhausted runs', () => {
    const onResumeRun = vi.fn();
    const onOpenCancel = vi.fn();
    const onOpenRework = vi.fn();

    const blockedBase: RunDetail = {
      id: 'run-wb-blocked',
      project_name: 'inmis',
      status: 'waiting',
      stages: {
        preparation: {
          label: '准备',
          state: 'waiting',
          items: [
            {
              id: 'source',
              stage_id: 'source',
              label: 'source',
              state: 'completed',
              detail: '',
            },
            {
              id: 'environment',
              stage_id: 'environment',
              label: 'environment',
              state: 'blocked',
              detail: '{"message": "sandbox missing", "type": "RuntimeError"}',
            },
          ],
        },
      },
      unblock_action: {
        can_unblock: true,
        block_kind: 'parked_escalated',
        recommended_instructions: 'Fix host sandbox',
        available_targets: [
          {
            ticket_id: 'root/environment',
            role: 'environment',
            display: 'environment',
            label: '准备环境',
            reworkable: false,
            state: 'parked',
          },
        ],
      },
    };

    const { rerender } = render(
      <WorkbenchView
        run={blockedBase}
        billing={null}
        capabilities={{ rework_run: true, cancel_run: true, view_messages: true, chat_supervisor: true }}
        sseStatus="connected"
        lastSyncedAt={null}
        focusedTaskId={null}
        onClearFocusedTask={() => {}}
        onRefresh={() => {}}
        onOpenWorkspace={() => {}}
        onOpenArtifacts={() => {}}
        onOpenArtifactViewer={() => {}}
        onOpenRework={onOpenRework}
        onResumeRun={onResumeRun}
        onContributeWiki={() => {}}
        onOpenCancel={onOpenCancel}
        onOpenSupervisor={() => {}}
      />,
    );

    expect(screen.queryByRole('button', { name: '暂停' })).toBeNull();
    const resumeBtn = screen.getByRole('button', { name: '继续' });
    expect(resumeBtn).toBeEnabled();
    fireEvent.click(resumeBtn);
    expect(onResumeRun).toHaveBeenCalledTimes(1);

    // Stale-running projection while live SQLite status is already parked_action_required with lease released
    rerender(
      <WorkbenchView
        run={{
          ...blockedBase,
          status: 'running',
          driver_health: { lease_held: false, status: 'parked_action_required' },
        }}
        billing={null}
        capabilities={{ rework_run: true, cancel_run: true, view_messages: true, chat_supervisor: true }}
        sseStatus="connected"
        lastSyncedAt={null}
        focusedTaskId={null}
        onClearFocusedTask={() => {}}
        onRefresh={() => {}}
        onOpenWorkspace={() => {}}
        onOpenArtifacts={() => {}}
        onOpenArtifactViewer={() => {}}
        onOpenRework={onOpenRework}
        onResumeRun={onResumeRun}
        onContributeWiki={() => {}}
        onOpenCancel={onOpenCancel}
        onOpenSupervisor={() => {}}
      />,
    );
    expect(screen.queryByRole('button', { name: '暂停' })).toBeNull();
    expect(screen.getByRole('button', { name: '继续' })).toBeEnabled();

    // Blocked Run with expired budget/deadline: keep 继续 enabled with in-place top-up prompt, never 暂停
    rerender(
      <WorkbenchView
        run={{
          ...blockedBase,
          budget: {
            max_seconds: 14400,
            remaining_seconds: 0,
            time_exhausted: true,
            max_tokens: 5_000_000,
            used_tokens: 1_200_000,
          },
          unblock_action: {
            ...blockedBase.unblock_action!,
            can_unblock: false,
            can_extend_budget: true,
            time_exhausted: true,
            token_exhausted: false,
            block_kind: 'budget_exhausted',
            disabled_reason: 'budget_or_quota_exhausted',
            recommended_instructions: 'Fix environment',
          },
        }}
        billing={null}
        capabilities={{ rework_run: true, cancel_run: true, view_messages: true, chat_supervisor: true }}
        sseStatus="connected"
        lastSyncedAt={null}
        focusedTaskId={null}
        onClearFocusedTask={() => {}}
        onRefresh={() => {}}
        onOpenWorkspace={() => {}}
        onOpenArtifacts={() => {}}
        onOpenArtifactViewer={() => {}}
        onOpenRework={onOpenRework}
        onResumeRun={onResumeRun}
        onContributeWiki={() => {}}
        onOpenCancel={onOpenCancel}
        onOpenSupervisor={() => {}}
      />,
    );
    expect(screen.queryByRole('button', { name: '暂停' })).toBeNull();
    const budgetResume = screen.getByRole('button', { name: '继续' });
    expect(budgetResume).toBeEnabled();
    fireEvent.click(budgetResume);
    expect(onResumeRun).toHaveBeenCalledTimes(2);
    expect(
      screen.getByText(/当前时间或 Token 预算已到期。无需新建迁移项目/),
    ).toBeInTheDocument();
  });

  it('ReworkModal prefills exhausted budgets, supports bidirectional cost-to-token linking, and switches to unlimited', async () => {
    const submitSpy = vi.spyOn(api, 'submitRework').mockResolvedValue({ ok: true });
    const onSubmitted = vi.fn();
    const onNotify = vi.fn();

    const exhaustedRun: RunDetail = {
      id: 'run-budget-expired',
      status: 'failed',
      budget: {
        max_seconds: 14400,
        remaining_seconds: 0,
        max_tokens: 5_000_000,
        used_tokens: 5_100_000,
        time_exhausted: true,
        token_exhausted: true,
        token_breakdown: {
          input_tokens: 1_000_000,
          cache_read_input_tokens: 3_500_000,
          cache_creation_input_tokens: 0,
          output_tokens: 600_000,
          total_tokens: 5_100_000,
          breakdown_complete: true,
        },
      },
      model_policy: {
        default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
        roles: {},
        stages: {},
      },
      unblock_action: {
        can_unblock: false,
        can_extend_budget: true,
        time_exhausted: true,
        token_exhausted: true,
        block_kind: 'budget_exhausted',
        disabled_reason: 'budget_or_quota_exhausted',
        recommended_targets: [],
        available_targets: [],
      },
    };
    const billing = {
      currency: 'USD' as const,
      soft_alert_usd: 15,
      default_max_hours: 4,
      default_max_tokens: 5_000_000,
      prices: {
        'openai/gpt-5.4': { input: 2.0, cache_read: 0.2, cache_write: 2.0, output: 10.0 },
      },
    };

    render(
      <ReworkModal
        open
        onOpenChange={() => {}}
        run={exhaustedRun}
        initialTargetIds={[]}
        initialInstructions=""
        initialResumeOnly
        billing={billing}
        onSubmitted={onSubmitted}
        onNotify={onNotify}
      />,
    );

    expect(screen.getByText('执行预算与追加配额')).toBeInTheDocument();
    expect(screen.getByText('阻塞、暂停或等待排查期间不计入执行时长。')).toBeInTheDocument();
    const hoursInput = screen.getByLabelText('追加执行时长（小时）') as HTMLInputElement;
    const tokensInput = screen.getByLabelText('追加 Token 预算') as HTMLInputElement;
    const costInput = screen.getByLabelText(/按预估消耗金额追加/) as HTMLInputElement;
    expect(hoursInput.value).toBe('4');
    expect(tokensInput.value).toBe('5000000');

    // Setting hours to 0 disables submit until positive top-up or unlimited switch
    fireEvent.change(hoursInput, { target: { value: '0' } });
    expect(screen.getByRole('button', { name: '原地继续执行' })).toBeDisabled();
    expect(screen.getByText(/请为已耗尽的预算维度填写大于 0 的追加值/)).toBeInTheDocument();

    // Quick chip +8h and bidirectional cost input update tokens cleanly
    fireEvent.click(screen.getByRole('button', { name: '+8h' }));
    expect(hoursInput.value).toBe('8');
    fireEvent.change(costInput, { target: { value: '10' } });
    expect(Number(tokensInput.value)).toBeGreaterThan(0);
    const submitBtn = screen.getByRole('button', { name: '原地继续执行' });
    expect(submitBtn).toBeEnabled();

    fireEvent.click(submitBtn);
    await waitFor(() => {
      expect(submitSpy).toHaveBeenCalledWith(
        'run-budget-expired',
        expect.objectContaining({
          resume_only: true,
          additional_seconds: 8 * 3600,
          additional_tokens: Number(tokensInput.value),
        }),
      );
    });

    // Switch to unlimited clears requirement for positive deltas and submits unlimited_budget: true
    submitSpy.mockClear();
    fireEvent.change(hoursInput, { target: { value: '0' } });
    fireEvent.click(screen.getByRole('switch', { name: '切换为无限预算' }));
    expect(screen.getByRole('button', { name: '原地继续执行' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '原地继续执行' }));
    await waitFor(() => {
      expect(submitSpy).toHaveBeenCalledWith(
        'run-budget-expired',
        expect.objectContaining({
          resume_only: true,
          unlimited_budget: true,
        }),
      );
    });
    submitSpy.mockRestore();
  });

  it('clicking Resume in App opens ReworkModal in resume-only mode instead of bypassing the budget dialog', async () => {
    const langSpy = vi.spyOn(getBridge(), 'getLanguage').mockResolvedValue('zh-CN');
    const submitSpy = vi.spyOn(api, 'submitRework').mockResolvedValue({ ok: true });
    vi.spyOn(api, 'bootstrap').mockResolvedValue({
      mode: 'desktop',
      auth_state: 'authenticated',
      capabilities: {
        view_runs: true,
        rework_run: true,
        view_artifacts: true,
        view_messages: true,
        create_run: true,
        cancel_run: true,
        chat_supervisor: true,
        configure_providers: true,
        configure_roles: true,
        configure_billing: true,
        configure_environment: true,
        local_folder_picker: true,
        open_workspace: true,
        open_artifacts: true,
        open_data_dir: true,
        wiki_contribute: true,
        remote_monitor_control: true,
        app_updates: true,
      },
      app_version: '2.0.0',
      workflow_version: 1,
      recent_runs: [
        {
          id: 'run-app-resume',
          project_name: 'SampleMod',
          status: 'failed',
          source_minecraft: '1.20.1',
          target_minecraft: '26.1',
        },
      ],
      billing: {
        currency: 'USD',
        soft_alert_usd: 15,
        default_max_hours: 4,
        default_max_tokens: 5_000_000,
        prices: {},
      },
    } as never);
    vi.spyOn(api, 'getRun').mockResolvedValue({
      id: 'run-app-resume',
      project_name: 'SampleMod',
      status: 'failed',
      budget: {
        max_seconds: 14400,
        remaining_seconds: 0,
        time_exhausted: true,
        max_tokens: 5_000_000,
        used_tokens: 1_000_000,
      },
      stages: {
        preparation: {
          label: '准备',
          state: 'failed',
          items: [
            {
              id: 'environment',
              stage_id: 'environment',
              label: 'environment',
              state: 'blocked',
              detail: 'budget expired',
            },
          ],
        },
      },
      unblock_action: {
        can_unblock: false,
        can_extend_budget: true,
        time_exhausted: true,
        token_exhausted: false,
        block_kind: 'budget_exhausted',
        disabled_reason: 'budget_or_quota_exhausted',
        recommended_targets: [],
        available_targets: [],
      },
    } as never);

    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <App />
      </QueryClientProvider>,
    );

    const resumeBtn = await screen.findByRole('button', { name: '继续' });
    expect(resumeBtn).toBeEnabled();
    fireEvent.click(resumeBtn);

    expect(await screen.findByText('执行预算与追加配额')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /原地继续执行/ })).toHaveAttribute('aria-checked', 'true');
    expect(submitSpy).not.toHaveBeenCalled();
    submitSpy.mockRestore();
    langSpy.mockRestore();
  });

  it('streams live extraction session on left pane and submits pure sanitized JSON on right pane without GitHub login', async () => {
    const pureJson = JSON.stringify(
      {
        schema_version: 2,
        id: '01234567-89ab-cdef-0123-456789abcdef',
        kind: 'platform',
        source: { minecraft: '1.20.1', loader: 'forge', loader_version: '47.3.0' },
        target: { minecraft: '1.21.1', loader: 'neoforge', loader_version: '21.1.215' },
        codemod_rules: [
          {
            id: 'import-entityrenderersevent',
            kind: 'java_import',
            source_value: 'net.minecraftforge.client.event.EntityRenderersEvent',
            target_value: 'net.neoforged.neoforge.client.event.EntityRenderersEvent',
          },
        ],
        entries: [
          {
            id: 'simplechannel-to-payload',
            category: 'networking',
            summary: 'SimpleChannel replaced by CustomPacketPayload',
            migration: 'Use CustomPacketPayload and PayloadRegistrar.',
            triples: [
              {
                subject: 'SimpleChannel',
                predicate: 'replaced_by',
                object: 'CustomPacketPayload',
              },
            ],
          },
        ],
      },
      null,
      2,
    );

    const startSpy = vi.spyOn(api, 'startWikiDistill').mockResolvedValue({
      session_id: 'sess-demo-01',
      instance_id: 'run-wiki-1',
      state: 'completed',
      events: [
        { seq: 1, ts: '2026-12-16T00:00:00Z', phase: 'versions', message: '已锁定版本对并隔离项目私有包' },
        { seq: 2, ts: '2026-12-16T00:00:01Z', phase: 'completed', message: '提炼完成，纯 JSON 已通过脱敏校验' },
      ],
      privacy_contract: [],
      worker_configured: true,
      draft_id: '01234567-89ab-cdef-0123-456789abcdef',
      json_content: pureJson,
      codemod_count: 1,
      entry_count: 1,
      submission_status: 'draft',
      receipt_id: null,
      error: null,
    });
    vi.spyOn(api, 'listWikiDrafts').mockResolvedValue({ drafts: [] });
    const submitSpy = vi.spyOn(api, 'submitWikiDraftJson').mockResolvedValue({
      id: '01234567-89ab-cdef-0123-456789abcdef',
      status: 'submitted',
      submission_mode: 'worker_json',
      worker_configured: true,
      receipt_id: 'wk-receipt-99',
      bytes_sent: pureJson.length,
    });
    vi.spyOn(api, 'getWikiDistillSession').mockResolvedValue({
      session_id: 'sess-demo-01',
      instance_id: 'run-wiki-1',
      state: 'completed',
      events: [
        { seq: 1, ts: '2026-12-16T00:00:00Z', phase: 'versions', message: '已锁定版本对并隔离项目私有包' },
        { seq: 2, ts: '2026-12-16T00:00:01Z', phase: 'completed', message: '提炼完成，纯 JSON 已通过脱敏校验' },
      ],
      privacy_contract: [],
      worker_configured: true,
      draft_id: '01234567-89ab-cdef-0123-456789abcdef',
      json_content: pureJson,
      codemod_count: 1,
      entry_count: 1,
      submission_status: 'submitted',
      receipt_id: 'wk-receipt-99',
      error: null,
    });

    const notifySpy = vi.fn();
    render(
      <WikiModal
        open
        onOpenChange={() => {}}
        activeRunId="run-wiki-1"
        autoDistillNonce={1}
        onNotify={notifySpy}
      />,
    );

    await waitFor(() => expect(startSpy).toHaveBeenCalledWith({ instance_id: 'run-wiki-1', force_restart: false }));

    const leftPane = screen.getByTestId('wiki-session-pane');
    const rightPane = screen.getByTestId('wiki-privacy-json-pane');
    expect(within(leftPane).getByText(/已锁定版本对并隔离项目私有包/)).toBeInTheDocument();
    expect(within(rightPane).getByText('提取范围与零用户数据说明')).toBeInTheDocument();
    expect(within(rightPane).getByText(/机械替换规则 1 项/)).toBeInTheDocument();
    expect(within(rightPane).getByText(/主谓宾踩坑图谱 1 项/)).toBeInTheDocument();

    const submitBtn = within(rightPane).getByRole('button', { name: '仅提交纯 JSON 到社区 Wiki' });
    fireEvent.click(submitBtn);

    await waitFor(() =>
      expect(submitSpy).toHaveBeenCalledWith('01234567-89ab-cdef-0123-456789abcdef'),
    );
    await waitFor(() =>
      expect(within(rightPane).getByText(/wk-receipt-99/)).toBeInTheDocument(),
    );
  });
});

describe('App automatic navigation after creating a project', () => {
  const fullCaps: Capabilities = {
    view_runs: true,
    rework_run: true,
    view_artifacts: true,
    view_messages: true,
    create_run: true,
    cancel_run: true,
    chat_supervisor: true,
    configure_providers: true,
    configure_roles: true,
    configure_billing: true,
    configure_environment: true,
    local_folder_picker: true,
    open_workspace: true,
    open_artifacts: true,
    open_data_dir: true,
    wiki_contribute: true,
    remote_monitor_control: true,
    app_updates: true,
  };

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('navigates immediately to the new project workbench when creating the first project from empty recent_runs', async () => {
    const newId = 'desktop-11112222333344445555666677778888';
    let bootstrapCallCount = 0;
    vi.spyOn(getBridge(), 'getLanguage').mockResolvedValue('zh-CN');
    vi.spyOn(getBridge(), 'getUpdateStatus').mockResolvedValue({
      status: 'idle',
      currentVersion: '2.0.0',
      latestVersion: null,
      releaseUrl: null,
      checkedAt: null,
      errorCode: null,
    });
    vi.spyOn(getBridge(), 'subscribeRunEvents').mockReturnValue(() => {});
    vi.spyOn(api, 'bootstrap').mockImplementation(async () => {
      bootstrapCallCount += 1;
      if (bootstrapCallCount === 1) {
        return {
          mode: 'desktop',
          auth_state: 'authenticated',
          capabilities: fullCaps,
          app_version: '2.0.0',
          workflow_version: 1,
          environment: { ready: true, checks: [] },
          model_config: {
            default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
            roles: {},
            stages: {},
          },
          recent_runs: [],
        };
      }
      // Simulate delayed bootstrap refresh returning the newly created run
      await new Promise((r) => setTimeout(r, 40));
      return {
        mode: 'desktop',
        auth_state: 'authenticated',
        capabilities: fullCaps,
        app_version: '2.0.0',
        workflow_version: 1,
        environment: { ready: true, checks: [] },
        model_config: {
          default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
          roles: {},
          stages: {},
        },
        recent_runs: [
          {
            id: newId,
            project_name: 'inmis',
            status: 'running',
            source_minecraft: '1.20.1',
            target_minecraft: '26.1',
          },
        ],
      };
    });
    vi.spyOn(api, 'createRun').mockResolvedValue({
      id: newId,
      project_name: 'inmis',
      status: 'preparing',
    });
    vi.spyOn(api, 'getRun').mockResolvedValue({
      id: newId,
      project_name: 'inmis',
      status: 'running',
      elapsed_seconds: 2,
      request: {
        source_minecraft: '1.20.1',
        target_minecraft: '26.1',
        source_loader: 'forge',
        target_loader: 'neoforge',
      },
      stages: {},
      graph: [],
      live_events: [],
      messages: [],
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <App />
      </QueryClientProvider>,
    );

    // Initially opens Launchpad because recent_runs is empty
    const remoteTab = await screen.findByRole('radio', {
      name: new RegExp(zhLocale.launchpad.sourceRemoteCardTitle),
    });
    fireEvent.click(remoteTab);
    const urlInput = screen.getByPlaceholderText(zhLocale.launchpad.repoPlaceholder);
    fireEvent.change(urlInput, { target: { value: 'https://github.com/Draylar/inmis.git' } });
    fireEvent.change(screen.getByLabelText(zhLocale.launchpad.projectName), {
      target: { value: 'inmis' },
    });

    const createBtn = screen.getByRole('button', { name: '创建项目并进入操作台' });
    fireEvent.click(createBtn);

    // Must transition into Workbench for 'inmis' and stay there (not kick back to Launchpad)
    await waitFor(() => {
      expect(screen.queryByRole('button', { name: '创建项目并进入操作台' })).not.toBeInTheDocument();
    });
    await waitFor(() => {
      expect(bootstrapCallCount).toBeGreaterThanOrEqual(2);
    });
    expect(screen.queryByRole('button', { name: '创建项目并进入操作台' })).not.toBeInTheDocument();
    expect(screen.getAllByText('inmis').length).toBeGreaterThanOrEqual(2);
  });

  it('switches active selection to the newly created project instead of reverting to an existing project', async () => {
    const oldId = 'desktop-aaaa0000000000000000000000000000';
    const newId = 'desktop-bbbb1111111111111111111111111111';
    let created = false;
    vi.spyOn(getBridge(), 'getLanguage').mockResolvedValue('zh-CN');
    vi.spyOn(getBridge(), 'getUpdateStatus').mockResolvedValue({
      status: 'idle',
      currentVersion: '2.0.0',
      latestVersion: null,
      releaseUrl: null,
      checkedAt: null,
      errorCode: null,
    });
    vi.spyOn(getBridge(), 'subscribeRunEvents').mockReturnValue(() => {});
    vi.spyOn(api, 'bootstrap').mockImplementation(async () => ({
      mode: 'desktop',
      auth_state: 'authenticated',
      capabilities: fullCaps,
      app_version: '2.0.0',
      workflow_version: 1,
      environment: { ready: true, checks: [] },
      model_config: {
        default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
        roles: {},
        stages: {},
      },
      recent_runs: created
        ? [
            { id: newId, project_name: 'new-mod', status: 'running', target_minecraft: '26.1' },
            { id: oldId, project_name: 'old-mod', status: 'succeeded', target_minecraft: '1.21.1' },
          ]
        : [{ id: oldId, project_name: 'old-mod', status: 'succeeded', target_minecraft: '1.21.1' }],
    }));
    vi.spyOn(api, 'createRun').mockImplementation(async () => {
      created = true;
      return { id: newId, project_name: 'new-mod', status: 'preparing' };
    });
    vi.spyOn(api, 'getRun').mockImplementation(async (rid: string) => ({
      id: rid,
      project_name: rid === newId ? 'new-mod' : 'old-mod',
      status: rid === newId ? 'running' : 'succeeded',
      elapsed_seconds: 5,
      stages: {},
      graph: [],
      live_events: [],
      messages: [],
    }));

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <App />
      </QueryClientProvider>,
    );

    const newProjectSidebarBtn = await screen.findByRole('button', { name: /新建迁移项目/ });
    fireEvent.click(newProjectSidebarBtn);

    const remoteTab = await screen.findByRole('radio', {
      name: new RegExp(zhLocale.launchpad.sourceRemoteCardTitle),
    });
    fireEvent.click(remoteTab);
    fireEvent.change(screen.getByPlaceholderText(zhLocale.launchpad.repoPlaceholder), {
      target: { value: 'https://github.com/example/new-mod.git' },
    });
    fireEvent.change(screen.getByLabelText(zhLocale.launchpad.projectName), {
      target: { value: 'new-mod' },
    });

    fireEvent.click(screen.getByRole('button', { name: '创建项目并进入操作台' }));

    await waitFor(() => {
      expect(screen.queryByRole('button', { name: '创建项目并进入操作台' })).not.toBeInTheDocument();
    });
    // Header h1 in Workbench displays the active project's name ('new-mod', not 'old-mod')
    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'new-mod' })).toBeInTheDocument();
    });
  });

  it('creates multiple Supervisor threads via sidebar watermark + button on cancelled runs and shows summarized titles', async () => {
    const runId = 'desktop-cccc2222222222222222222222222222';
    vi.spyOn(getBridge(), 'getLanguage').mockResolvedValue('zh-CN');
    vi.spyOn(getBridge(), 'getUpdateStatus').mockResolvedValue({
      status: 'idle',
      currentVersion: '2.0.0',
      latestVersion: null,
      releaseUrl: null,
      checkedAt: null,
      errorCode: null,
    });
    vi.spyOn(getBridge(), 'subscribeRunEvents').mockReturnValue(() => {});

    const threadSummaries = [
      {
        thread_id: 'default',
        title: '配方注册冲突排查',
        title_source: 'llm' as const,
        turn_count: 1,
        message_count: 2,
        created_at: 1700000100,
        updated_at: 1700000110,
      },
      {
        thread_id: 't-fallback-1',
        title: 'Mixin 注入签名不匹配',
        title_source: 'fallback' as const,
        turn_count: 1,
        message_count: 2,
        created_at: 1700000050,
        updated_at: 1700000060,
      },
    ];

    vi.spyOn(api, 'bootstrap').mockResolvedValue({
      mode: 'desktop',
      auth_state: 'authenticated',
      capabilities: fullCaps,
      app_version: '2.0.0',
      workflow_version: 1,
      environment: { ready: true, checks: [] },
      model_config: {
        default: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
        roles: {},
        stages: {},
      },
      recent_runs: [
        {
          id: runId,
          project_name: 'inmis',
          status: 'cancelled',
          target_minecraft: '26.1',
          message_count: 2,
          chat_threads: threadSummaries,
        },
      ],
    });
    vi.spyOn(api, 'getRun').mockResolvedValue({
      id: runId,
      project_name: 'inmis',
      status: 'cancelled',
      elapsed_seconds: 12,
      stages: {},
      graph: [],
      live_events: [],
      chat_threads: threadSummaries,
      messages: [
        {
          id: 'm1',
          role: 'user',
          state: 'completed',
          created: 1700000100,
          thread_id: 'default',
          content: '[Node: coder]\n请问配方注册为什么崩溃？',
        },
        {
          id: 'm1.reply',
          role: 'supervisor',
          state: 'completed',
          created: 1700000110,
          thread_id: 'default',
          content: 'RecipeSerializer 注册键重复。',
        },
        {
          id: 'm2',
          role: 'user',
          state: 'completed',
          created: 1700000050,
          thread_id: 't-fallback-1',
          content: 'Mixin 注入签名不匹配怎么修？',
        },
        {
          id: 'm2.reply',
          role: 'supervisor',
          state: 'completed',
          created: 1700000060,
          thread_id: 't-fallback-1',
          content: '更新 target 描述符即可。',
        },
      ],
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <App />
      </QueryClientProvider>,
    );

    const sidebar = await screen.findByRole('complementary', { name: zhLocale.app.navAria });
    // Sidebar renders summarized conversation titles instead of a single generic "Supervisor 对话" row
    expect(await within(sidebar).findByRole('button', { name: /配方注册冲突排查/ })).toBeInTheDocument();
    expect(within(sidebar).getByRole('button', { name: /Mixin 注入签名不匹配/ })).toBeInTheDocument();
    expect(within(sidebar).queryByRole('button', { name: 'Supervisor 对话' })).toBeNull();

    // Clicking the watermark + button twice creates two distinct blank conversation threads
    const newChatBtn = within(sidebar).getByTestId(`sidebar-new-chat-${runId}`);
    fireEvent.click(newChatBtn);
    await waitFor(() => {
      expect(within(sidebar).getAllByRole('button', { name: /新对话/ })).toHaveLength(1);
    });
    expect(screen.getByPlaceholderText(/向 Supervisor 提问/)).not.toBeDisabled();
    expect(screen.getByTestId('supervisor-context-strip')).toHaveTextContent(
      zhLocale.supervisor.pausedContextBanner,
    );

    fireEvent.click(newChatBtn);
    await waitFor(() => {
      expect(within(sidebar).getAllByRole('button', { name: /新对话/ })).toHaveLength(2);
    });

    // Clicking a summarized thread row switches directly to that thread
    fireEvent.click(within(sidebar).getByRole('button', { name: /Mixin 注入签名不匹配/ }));
    expect(await screen.findByText('更新 target 描述符即可。')).toBeInTheDocument();
    expect(screen.getByTestId('supervisor-active-thread-title')).toHaveTextContent(
      'Mixin 注入签名不匹配',
    );
  });
});
