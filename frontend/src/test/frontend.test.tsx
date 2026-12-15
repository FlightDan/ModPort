import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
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
  UpdateStatus,
} from '../api/types';
import { StageOverridesModal } from '../components/Modals/AllModals';
import { BillingTab } from '../components/Settings/BillingTab';
import { EnvironmentTab } from '../components/Settings/EnvironmentTab';
import { ProvidersTab } from '../components/Settings/ProvidersTab';
import { RolesTab } from '../components/Settings/RolesTab';
import { SettingsView } from '../components/Settings/SettingsView';
import { SidebarRail } from '../components/Shell/SidebarRail';
import '../i18n';
import enLocale from '../i18n/locales/en.json';
import zhLocale from '../i18n/locales/zh-CN.json';
import { buildDagLayout } from '../lib/dagLayout';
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
  resolvePriceForContext,
  safeContributionUrl,
} from '../lib/format';
import { loadSelfCheckState, toggleSelfCheckItem } from '../lib/selfCheck';
import type { WorkbenchTask } from '../lib/stageMap';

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
    expect(layout.focusNodeId).toBe('task-mixin');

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

describe('SettingsView provider removal and stale role/fallback/stage reconciliation', () => {
  afterEach(() => {
    cleanup();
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

  it('provides common context window tier presets dropdown while preserving direct numeric entry', () => {
    render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));

    const ctxInput = screen.getByLabelText('上下文窗口 · Tokens');
    expect(ctxInput).toHaveValue(200000);

    fireEvent.click(screen.getByRole('button', { name: '选择常见上下文窗口档位' }));
    fireEvent.click(screen.getByRole('option', { name: /272K/ }));
    expect(ctxInput).toHaveValue(272000);

    fireEvent.click(screen.getByRole('button', { name: '选择常见上下文窗口档位' }));
    fireEvent.click(screen.getByRole('option', { name: /^1M/ }));
    expect(ctxInput).toHaveValue(1000000);

    fireEvent.change(ctxInput, { target: { value: '131072' } });
    expect(ctxInput).toHaveValue(131072);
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

  it('uses 默认 fallback 模型 and supports 同主编码 / 同架构规划 quick actions', () => {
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

    const { container } = render(<RolesHarness initial={initial} />);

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

    // Default fallback row syncs to coder on click and disables once matched
    const defaultBtn = buttonOf('default')!;
    expect(defaultBtn.textContent?.trim()).toBe('同主编码');
    expect(defaultBtn).not.toBeDisabled();
    fireEvent.click(defaultBtn);
    expect(selectsOf('default').map((s) => s.value)).toEqual(['openai/gpt-6.1-terra', 'high']);
    expect(buttonOf('default')).toBeDisabled();

    // Contract review and supervisor sync to planner on click and disable once matched
    for (const role of ['contract_review', 'supervisor'] as const) {
      const btn = buttonOf(role)!;
      expect(btn.textContent?.trim()).toBe('同架构规划');
      expect(btn).not.toBeDisabled();
      fireEvent.click(btn);
      expect(selectsOf(role).map((s) => s.value)).toEqual(['openai/gpt-6.2-sol', 'high']);
      expect(buttonOf(role)).toBeDisabled();
    }

    // Summary row has no quick-sync button
    expect(buttonOf('summary')).toBeNull();
  });
});
