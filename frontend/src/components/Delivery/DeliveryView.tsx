import * as Checkbox from '@radix-ui/react-checkbox';
import { Check, FolderOpen } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { Capabilities, DeliveryGate, RunDetail } from '../../api/types';
import { formatBytes } from '../../lib/format';
import {
  DEFAULT_SELF_CHECK_KEYS,
  loadSelfCheckState,
  toggleSelfCheckItem,
} from '../../lib/selfCheck';
import { Button, StatusPill, cn } from '../ui/Primitives';

function gateTone(status: DeliveryGate['status']): 'patina' | 'oxide' | 'brass' | 'neutral' {
  if (status === 'passed') return 'patina';
  if (status === 'failed') return 'oxide';
  if (status === 'deferred') return 'brass';
  return 'neutral';
}

export function DeliveryView({
  run,
  capabilities,
  onOpenArtifact,
  onOpenArtifactsFolder,
  onOpenSupervisor,
  onOpenRework,
}: {
  run: RunDetail;
  capabilities: Capabilities;
  onOpenArtifact: (filename: string) => void;
  onOpenArtifactsFolder: () => void;
  onOpenSupervisor: () => void;
  onOpenRework: () => void;
}) {
  const { t } = useTranslation();
  const delivery = run.delivery;
  const gates = delivery?.gates ?? [];
  const passedCount = delivery?.passed_gates ?? gates.filter((g) => g.status === 'passed').length;
  const totalCount = delivery?.total_gates ?? (gates.length || 3);
  const allPassed = Boolean(delivery?.all_hard_gates_passed);

  const checkKeys =
    delivery?.pending_verification && delivery.pending_verification.length > 0
      ? delivery.pending_verification
      : [...DEFAULT_SELF_CHECK_KEYS];

  const [checkedMap, setCheckedMap] = useState<Record<string, boolean>>(() =>
    loadSelfCheckState(run.id),
  );

  useEffect(() => {
    setCheckedMap(loadSelfCheckState(run.id));
  }, [run.id]);

  const checkedCount = checkKeys.filter((k) => checkedMap[k]).length;

  function handleToggle(key: string) {
    setCheckedMap(toggleSelfCheckItem(run.id, key));
  }

  return (
    <div className="flex-1 overflow-y-auto min-h-0">
      <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,1fr)_440px] min-h-full">
        {/* LEFT COLUMN: Deterministic Hard Gates (Solid Patina Boundary) */}
        <section className="flex flex-col gap-5 p-6 border-b border-rule xl:border-b-0 xl:border-r">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <h2 className="text-[15px] font-semibold text-ink-primary">
                {t('delivery.verifiedTitle', { passed: passedCount, total: totalCount })}
              </h2>
              <p className="mt-1 text-[12px] text-ink-secondary leading-relaxed">
                {t('delivery.verifiedDesc')}
              </p>
            </div>
            <span
              className={cn(
                'text-[12px] font-medium shrink-0',
                allPassed ? 'text-patina' : 'text-brass',
              )}
            >
              {allPassed ? t('delivery.reproducible') : t('delivery.incomplete')}
            </span>
          </div>

          <div className="flex flex-col divide-y divide-rule border-y border-rule">
            {gates.map((gate) => {
              const idxLabel = String(gate.index).padStart(2, '0');
              const gateName = t(`delivery.gateNames.${gate.id}`, { defaultValue: gate.id });
              const metricPairs = Object.entries(gate.metrics ?? {})
                .filter(([, v]) => v !== null && v !== undefined)
                .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.length : String(v)}`);

              return (
                <div key={gate.id} className="py-4 flex flex-col gap-1.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2.5 min-w-0">
                      <span className="font-mono text-[11.5px] font-semibold text-patina">
                        {idxLabel}
                      </span>
                      <span className="text-[13.5px] font-semibold text-ink-primary">{gateName}</span>
                      <StatusPill tone={gateTone(gate.status)}>
                        {t(`delivery.gateStatus.${gate.status}`, { defaultValue: gate.status })}
                      </StatusPill>
                    </div>
                    {gate.available && capabilities.view_artifacts ? (
                      <button
                        type="button"
                        onClick={() => onOpenArtifact(gate.artifact)}
                        className="foundry-btn text-[12px] text-ink-secondary hover:text-patina shrink-0"
                      >
                        {t('delivery.viewReport')}
                      </button>
                    ) : (
                      <span className="text-[11.5px] text-ink-muted shrink-0">{t('delivery.noReport')}</span>
                    )}
                  </div>

                  <div className="pl-6 flex flex-col gap-1">
                    <div className="font-mono text-[11.5px] text-ink-muted">
                      artifacts/{gate.artifact}
                    </div>
                    <p className="text-[12.5px] text-ink-secondary">
                      {gate.summary ||
                        (gate.status === 'deferred'
                          ? t('delivery.deferredDesc')
                          : t('delivery.pendingDesc'))}
                    </p>
                    {metricPairs.length > 0 && (
                      <div className="font-mono text-[11.5px] text-ink-muted">
                        {metricPairs.join(' · ')}
                      </div>
                    )}
                    {gate.errors && gate.errors.length > 0 && (
                      <ul className="mt-1 flex flex-col gap-1 text-[12px] text-oxide-text">
                        {gate.errors.map((err, idx) => (
                          <li key={idx} className="font-mono break-words">
                            • {err}
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          {/* Exported JAR bar */}
          <div className="rounded-[6px] border border-rule bg-bench p-4 flex flex-col gap-2.5">
            {delivery?.jars && delivery.jars.length > 0 ? (
              delivery.jars.map((jar) => (
                <div key={jar.relative_path || jar.name} className="flex flex-wrap items-center justify-between gap-3">
                  <div className="min-w-0">
                    <div className="font-mono text-[13px] font-semibold text-ink-primary break-all">
                      {jar.name}
                    </div>
                    <div className="mt-0.5 font-mono text-[11.5px] text-ink-muted break-all">
                      {jar.relative_path}
                      {jar.size_bytes != null ? ` · ${formatBytes(jar.size_bytes)}` : ''}
                    </div>
                  </div>
                  {capabilities.open_artifacts && (
                    <Button size="sm" onClick={onOpenArtifactsFolder}>
                      <FolderOpen className="h-3.5 w-3.5" />
                      {t('delivery.openInFileManager')}
                    </Button>
                  )}
                </div>
              ))
            ) : (
              <div className="text-[12px] text-ink-muted">{t('delivery.noJars')}</div>
            )}
          </div>

          {/* Key source diff summary */}
          {delivery?.diff_files && delivery.diff_files.length > 0 && (
            <div className="flex flex-col gap-2">
              <div className="flex items-center justify-between text-[12px]">
                <span className="font-semibold text-ink-primary">{t('delivery.diffHeading')}</span>
                <span className="font-mono text-[11px] text-ink-muted">
                  {t('delivery.fileCount', { count: delivery.diff_files.length })}
                </span>
              </div>
              <div className="divide-y divide-rule/70 border-t border-rule">
                {delivery.diff_files.map((df) => (
                  <div
                    key={df.path}
                    className="flex flex-wrap items-center justify-between gap-2 py-2.5 text-[12px]"
                  >
                    <span className="font-mono text-ink-secondary break-all min-w-0 flex-1">{df.path}</span>
                    <div className="flex items-center gap-3 shrink-0 font-mono text-[11.5px]">
                      {df.added != null && <span className="text-patina">+{df.added}</span>}
                      {df.removed != null && <span className="text-oxide">-{df.removed}</span>}
                      {df.note && <span className="font-sans text-ink-muted">{df.note}</span>}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </section>

        {/* RIGHT COLUMN: Honest In-Game Verification Boundary (Dashed Warm Brass) */}
        <section className="flex flex-col justify-between gap-5 p-6 bg-canvas border-t border-dashed border-brass-rule xl:border-t-0 xl:border-l">
          <div className="flex flex-col gap-4">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h2 className="text-[15px] font-semibold text-brass">
                  {t('delivery.honestTitle')}
                </h2>
                <p className="mt-1 text-[12px] text-ink-secondary leading-relaxed">
                  {t('delivery.honestDesc')}
                </p>
              </div>
              <StatusPill tone="brass" className="tabular-nums">
                {t('delivery.selfCheckCount', { checked: checkedCount, total: checkKeys.length })}
              </StatusPill>
            </div>

            <div className="flex flex-col gap-3">
              {checkKeys.map((key) => {
                const isChecked = Boolean(checkedMap[key]);
                const title = t(`delivery.checks.${key}.title`, { defaultValue: key });
                const desc = t(`delivery.checks.${key}.desc`, { defaultValue: '' });
                return (
                  <label
                    key={key}
                    className={cn(
                      'flex items-start gap-3 rounded-[6px] border p-3.5 cursor-pointer transition-colors duration-150',
                      isChecked
                        ? 'border-patina-rule bg-patina-tint/75'
                        : 'border-rule bg-bench hover:border-brass-rule',
                    )}
                  >
                    <Checkbox.Root
                      checked={isChecked}
                      onCheckedChange={() => handleToggle(key)}
                      className={cn(
                        'mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-[3px] border transition-colors',
                        isChecked
                          ? 'border-patina bg-patina text-patina-ink'
                          : 'border-rule-strong bg-canvas',
                      )}
                    >
                      <Checkbox.Indicator>
                        <Check className="h-3 w-3 stroke-[3]" />
                      </Checkbox.Indicator>
                    </Checkbox.Root>
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-[13px] font-semibold text-ink-primary">{title}</span>
                        <span
                          className={cn(
                            'text-[11px] font-medium shrink-0',
                            isChecked ? 'text-patina' : 'text-brass',
                          )}
                        >
                          {isChecked ? t('delivery.checkedLocal') : t('delivery.pendingInGame')}
                        </span>
                      </div>
                      {desc && (
                        <p className="mt-1 text-[12px] text-ink-secondary leading-relaxed">{desc}</p>
                      )}
                    </div>
                  </label>
                );
              })}
            </div>
          </div>

          <div className="flex flex-col gap-3 pt-4 border-t border-dashed border-brass-rule/70">
            <div className="rounded-[4px] border border-dashed border-brass-rule bg-brass-tint/60 p-3 text-[11.5px] text-ink-secondary leading-relaxed">
              {t('delivery.honestNote')}
            </div>
            <div className="flex flex-wrap items-center justify-end gap-2">
              {capabilities.view_messages && (
                <Button size="sm" onClick={onOpenSupervisor}>
                  {t('delivery.reviewInSession')}
                </Button>
              )}
              {capabilities.rework_run && (
                <Button size="sm" variant="default" onClick={onOpenRework} className="border-brass-rule text-ink-primary hover:border-brass">
                  {t('delivery.foundIssueRework')}
                </Button>
              )}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
