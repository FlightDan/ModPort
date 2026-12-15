import {
  Bell,
  Check,
  Code2,
  Copy,
  Download,
  Moon,
  Palette,
  PanelLeft,
  PanelRight,
  Plus,
  RotateCcw,
  Save,
  Sun,
  Trash2,
  Undo2,
  Upload,
  X,
} from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { contrastRatio, wcagGrade } from '../../lib/colorMath';
import {
  SEED_KEYS,
  TOKEN_GROUPS,
  bakeGradeIntoSeeds,
  formatThemeCss,
  formatThemeJson,
  parseImportedThemeJson,
  type SeedKey,
  type ThemeGrade,
  type ThemeRecipe,
  type ThemeTokenKey,
  type ThemeTokens,
} from '../../lib/themeEngine';
import { Button, FoundryModal, cn } from '../ui/Primitives';
import { ColorPickerLab } from './ColorPickerLab';

type StudioTab = 'core' | 'grade' | 'tokens';
type TransferTab = 'css' | 'json' | 'import';

function MasterGradeSlider({
  code,
  label,
  value,
  min,
  max,
  gradient,
  onChange,
  onReset,
}: {
  code: string;
  label: string;
  value: number;
  min: number;
  max: number;
  gradient: string;
  onChange: (next: number) => void;
  onReset: () => void;
}) {
  const display = value > 0 ? `+${Math.round(value)}` : `${Math.round(value)}`;
  return (
    <div className="grid grid-cols-[74px_1fr_46px] items-center gap-2">
      <button
        type="button"
        onDoubleClick={onReset}
        onClick={value !== 0 ? onReset : undefined}
        title={label}
        className="flex items-center gap-1.5 text-left min-w-0"
      >
        <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-[3px] border border-rule bg-rail font-mono text-[10px] font-semibold text-ink-primary">
          {code}
        </span>
        <span className="truncate text-[11px] text-ink-secondary">{label}</span>
      </button>

      <div className="relative flex items-center">
        <span
          aria-hidden="true"
          className="pointer-events-none absolute left-1/2 top-0 bottom-0 w-[1px] bg-white/55"
        />
        <input
          type="range"
          min={min}
          max={max}
          step={1}
          value={Math.round(value)}
          aria-label={label}
          onChange={(ev) => onChange(Number(ev.target.value))}
          className="foundry-color-slider"
          style={{ background: gradient }}
        />
      </div>

      <span
        className={cn(
          'text-right font-mono text-[11px] tabular-nums',
          value === 0 ? 'text-ink-muted' : 'text-patina font-medium',
        )}
      >
        {display}
      </span>
    </div>
  );
}

export function ThemeStudioDrawer({
  open,
  onClose,
  allThemes,
  activeThemeId,
  workingRecipe,
  tokens,
  colorScheme,
  canUndo,
  onSelectTheme,
  onUpdateSeed,
  onUpdateGrade,
  onResetGrade,
  onBakeGrade,
  onSetTokenOverride,
  onClearTokenOverride,
  onClearAllOverrides,
  onFlipLightDark,
  onResetToActivePreset,
  onSaveTheme,
  onDeleteCustomTheme,
  onImportRecipe,
  onUndo,
  onPreviewBanner,
  onNotify,
}: {
  open: boolean;
  onClose: () => void;
  allThemes: ThemeRecipe[];
  activeThemeId: string;
  workingRecipe: ThemeRecipe;
  tokens: ThemeTokens;
  colorScheme: 'dark' | 'light';
  canUndo: boolean;
  onSelectTheme: (themeId: string) => void;
  onUpdateSeed: (key: SeedKey, hex: string, coalesceMs?: number) => void;
  onUpdateGrade: (patch: Partial<ThemeGrade>, coalesceMs?: number) => void;
  onResetGrade: () => void;
  onBakeGrade: () => void;
  onSetTokenOverride: (tokenKey: ThemeTokenKey, hex: string, coalesceMs?: number) => void;
  onClearTokenOverride: (tokenKey: ThemeTokenKey) => void;
  onClearAllOverrides: () => void;
  onFlipLightDark: () => void;
  onResetToActivePreset: () => void;
  onSaveTheme: (name: string, asNew: boolean) => void;
  onDeleteCustomTheme: (themeId: string) => void;
  onImportRecipe: (recipe: ThemeRecipe) => void;
  onUndo: () => void;
  onPreviewBanner: () => void;
  onNotify?: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [dockSide, setDockSide] = useState<'right' | 'left'>('right');
  const [activeTab, setActiveTab] = useState<StudioTab>('core');
  const [selectedSeed, setSelectedSeed] = useState<SeedKey>('accent');
  const [selectedToken, setSelectedToken] = useState<ThemeTokenKey>('--bg-canvas');
  const [selectedTokenGroup, setSelectedTokenGroup] = useState<
    'surfaces' | 'ink' | 'accent' | 'signal' | 'boundary' | 'banners'
  >('surfaces');
  const [nameDraft, setNameDraft] = useState<string>(workingRecipe.name);
  const [transferOpen, setTransferOpen] = useState(false);
  const [transferTab, setTransferTab] = useState<TransferTab>('css');
  const [importDraft, setImportDraft] = useState('');
  const [importError, setImportError] = useState<string | null>(null);
  const [copiedTransfer, setCopiedTransfer] = useState(false);

  const activeThemeObj = useMemo(
    () => allThemes.find((th) => th.id === activeThemeId) ?? allThemes[0],
    [activeThemeId, allThemes],
  );
  const isCustomActive = Boolean(activeThemeObj && !activeThemeObj.builtIn);

  useEffect(() => {
    setNameDraft(workingRecipe.name);
  }, [activeThemeId, workingRecipe.name]);

  // Escape closes drawer (when modal isn't open)
  useEffect(() => {
    if (!open || transferOpen) return undefined;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        onClose();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, open, transferOpen]);

  const gradedPreviewSeeds = useMemo(
    () => bakeGradeIntoSeeds(workingRecipe.seeds, workingRecipe.grade),
    [workingRecipe.grade, workingRecipe.seeds],
  );

  const hasGradeChanges =
    workingRecipe.grade.r !== 0 ||
    workingRecipe.grade.g !== 0 ||
    workingRecipe.grade.b !== 0 ||
    workingRecipe.grade.brightness !== 0 ||
    workingRecipe.grade.saturation !== 0 ||
    workingRecipe.grade.contrast !== 0;

  const overrideCount = Object.keys(workingRecipe.overrides).length;
  const textContrast = contrastRatio(tokens['--ink-primary'], tokens['--bg-canvas']);
  const textGrade = wcagGrade(textContrast);
  const btnContrast = contrastRatio(tokens['--accent-patina-ink'], tokens['--accent-patina']);
  const btnGrade = wcagGrade(btnContrast);

  const cssOutput = useMemo(() => formatThemeCss(workingRecipe), [workingRecipe]);
  const jsonOutput = useMemo(() => formatThemeJson(workingRecipe), [workingRecipe]);

  const activeGroupKeys = useMemo(
    () => TOKEN_GROUPS.find((g) => g.groupId === selectedTokenGroup)?.keys ?? TOKEN_GROUPS[0].keys,
    [selectedTokenGroup],
  );

  function presetDisplayName(theme: ThemeRecipe): string {
    if (theme.builtIn) {
      return t(`themeStudio.presets.${theme.id}`, { defaultValue: theme.name });
    }
    return theme.name;
  }

  function handleSaveCurrent(asNew: boolean) {
    const trimmed = nameDraft.trim() || `${presetDisplayName(activeThemeObj)} Copy`;
    onSaveTheme(trimmed, asNew);
    onNotify?.('success', t('themeStudio.savedToast', { name: trimmed }));
  }

  async function handleCopyTransfer(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedTransfer(true);
      window.setTimeout(() => setCopiedTransfer(false), 1500);
    } catch {
      onNotify?.('warning', t('themeStudio.copyFailed'));
    }
  }

  function handleDownloadJson() {
    const blob = new Blob([jsonOutput], { type: 'application/json;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    const slug = (workingRecipe.name || 'modport-theme')
      .toLowerCase()
      .replace(/[^a-z0-9\u4e00-\u9fa5_-]+/g, '-')
      .replace(/^-|-$/g, '');
    link.href = url;
    link.download = `${slug || 'modport-theme'}.json`;
    link.click();
    URL.revokeObjectURL(url);
  }

  function handleApplyImport() {
    const parsed = parseImportedThemeJson(importDraft);
    if (!parsed) {
      setImportError(t('themeStudio.importInvalid'));
      return;
    }
    setImportError(null);
    onImportRecipe(parsed);
    setImportDraft('');
    setTransferOpen(false);
    onNotify?.('success', t('themeStudio.importedToast', { name: parsed.name }));
  }

  function contrastToneClass(grade: ReturnType<typeof wcagGrade>): string {
    if (grade === 'AAA' || grade === 'AA') return 'text-patina';
    if (grade === 'AA+') return 'text-brass';
    return 'text-oxide-text';
  }

  return (
    <>
      <aside
        aria-label={t('themeStudio.title')}
        aria-hidden={!open}
        data-open={open ? 'true' : 'false'}
        data-side={dockSide}
        className={cn(
          'foundry-studio-drawer fixed inset-y-0 z-40 flex w-[356px] max-w-[calc(100vw-12px)] flex-col bg-rail text-ink-primary shadow-2xl',
          dockSide === 'right' ? 'right-0 border-l border-rule-strong' : 'left-0 border-r border-rule-strong',
        )}
      >
        {/* TOP HEADER */}
        <header className="flex items-center justify-between gap-2 border-b border-rule px-3.5 py-2.5 shrink-0">
          <div className="flex items-center gap-2 min-w-0">
            <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-[4px] border border-patina-rule bg-patina-tint text-patina">
              <Palette className="h-3.5 w-3.5" />
            </span>
            <span className="text-[13px] font-semibold text-ink-primary truncate">
              {t('themeStudio.title')}
            </span>
            <span className="rounded-[3px] border border-rule bg-bench px-1.5 py-0.5 font-mono text-[10px] text-ink-secondary shrink-0">
              {colorScheme === 'light' ? t('themeStudio.schemeLight') : t('themeStudio.schemeDark')}
            </span>
          </div>

          <div className="flex items-center gap-1 shrink-0">
            <button
              type="button"
              disabled={!canUndo}
              onClick={onUndo}
              title={t('themeStudio.undo')}
              aria-label={t('themeStudio.undo')}
              className="foundry-btn inline-flex h-7 w-7 items-center justify-center rounded-[4px] text-ink-secondary hover:bg-hover hover:text-ink-primary disabled:opacity-35"
            >
              <Undo2 className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              onClick={() => setDockSide((prev) => (prev === 'right' ? 'left' : 'right'))}
              title={t('themeStudio.switchDockSide')}
              aria-label={t('themeStudio.switchDockSide')}
              className="foundry-btn inline-flex h-7 w-7 items-center justify-center rounded-[4px] text-ink-secondary hover:bg-hover hover:text-ink-primary"
            >
              {dockSide === 'right' ? (
                <PanelLeft className="h-3.5 w-3.5" />
              ) : (
                <PanelRight className="h-3.5 w-3.5" />
              )}
            </button>
            <button
              type="button"
              onClick={onResetToActivePreset}
              title={t('themeStudio.resetPreset')}
              aria-label={t('themeStudio.resetPreset')}
              className="foundry-btn inline-flex h-7 w-7 items-center justify-center rounded-[4px] text-ink-secondary hover:bg-hover hover:text-ink-primary"
            >
              <RotateCcw className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              onClick={onClose}
              title={t('app.close')}
              aria-label={t('app.close')}
              className="foundry-btn inline-flex h-7 w-7 items-center justify-center rounded-[4px] text-ink-secondary hover:bg-hover hover:text-ink-primary"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </header>

        {/* PRESETS & THEME MANAGEMENT */}
        <div className="flex flex-col gap-1.5 border-b border-rule px-3.5 py-2 shrink-0">
          <div className="flex items-center justify-between text-[10.5px] text-ink-muted">
            <span>{t('themeStudio.presetsHeading')}</span>
            <span className="font-mono text-[10px]">Alt+Shift+T</span>
          </div>

          <div className="grid grid-cols-2 gap-1 max-h-[92px] overflow-y-auto pr-0.5">
            {allThemes.map((theme) => {
              const selected = theme.id === activeThemeId;
              return (
                <div
                  key={theme.id}
                  className={cn(
                    'group flex items-center justify-between gap-1 rounded-[4px] border px-2 py-1 transition-colors',
                    selected
                      ? 'border-patina-rule bg-patina-tint text-ink-primary'
                      : 'border-rule bg-bench text-ink-secondary hover:border-rule-strong hover:text-ink-primary',
                  )}
                >
                  <button
                    type="button"
                    onClick={() => onSelectTheme(theme.id)}
                    className="flex flex-1 items-center gap-1.5 min-w-0 text-left"
                  >
                    <span className="inline-flex h-3 w-4.5 shrink-0 overflow-hidden rounded-[2px] border border-rule-strong">
                      <span className="h-full w-1/2" style={{ backgroundColor: theme.seeds.canvas }} />
                      <span className="h-full w-1/2" style={{ backgroundColor: theme.seeds.accent }} />
                    </span>
                    <span className="truncate text-[11px] font-medium">
                      {presetDisplayName(theme)}
                    </span>
                  </button>
                  {!theme.builtIn && (
                    <button
                      type="button"
                      onClick={() => onDeleteCustomTheme(theme.id)}
                      title={t('themeStudio.deleteTheme')}
                      aria-label={t('themeStudio.deleteTheme')}
                      className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-[3px] text-ink-muted hover:bg-oxide-tint hover:text-oxide-text"
                    >
                      <Trash2 className="h-3 w-3" />
                    </button>
                  )}
                </div>
              );
            })}
          </div>

          <div className="flex items-center gap-1.5">
            <input
              type="text"
              value={nameDraft}
              onChange={(ev) => setNameDraft(ev.target.value)}
              placeholder={t('themeStudio.themeNamePlaceholder')}
              aria-label={t('themeStudio.themeNamePlaceholder')}
              className="h-7 flex-1 min-w-0 rounded-[4px] border border-rule bg-canvas px-2 text-[11.5px] text-ink-primary placeholder:text-ink-muted focus:border-patina focus:outline-none"
            />
            {isCustomActive && (
              <Button size="sm" onClick={() => handleSaveCurrent(false)}>
                <Save className="h-3 w-3" />
                {t('app.save')}
              </Button>
            )}
            <Button size="sm" variant="primary" onClick={() => handleSaveCurrent(true)}>
              <Plus className="h-3 w-3" />
              {t('themeStudio.saveNew')}
            </Button>
          </div>
        </div>

        {/* MODE TABS */}
        <div
          role="tablist"
          aria-label={t('themeStudio.modeTabsAria')}
          className="grid grid-cols-3 border-b border-rule px-3.5 shrink-0"
        >
          {(
            [
              { id: 'core', label: t('themeStudio.tabs.core') },
              { id: 'grade', label: t('themeStudio.tabs.grade') },
              { id: 'tokens', label: t('themeStudio.tabs.tokens') },
            ] as const
          ).map((tabItem) => {
            const active = activeTab === tabItem.id;
            return (
              <button
                key={tabItem.id}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setActiveTab(tabItem.id)}
                className={cn(
                  'relative py-2.5 text-center text-[12px] transition-colors',
                  active ? 'font-semibold text-ink-primary' : 'text-ink-secondary hover:text-ink-primary',
                )}
              >
                <span>{tabItem.label}</span>
                {tabItem.id === 'grade' && hasGradeChanges && (
                  <span className="ml-1 inline-block h-1.5 w-1.5 rounded-full bg-patina align-middle" />
                )}
                {tabItem.id === 'tokens' && overrideCount > 0 && (
                  <span className="ml-1 font-mono text-[10px] text-patina">{overrideCount}</span>
                )}
                {active && <span className="absolute inset-x-1 bottom-0 h-[2px] bg-patina" />}
              </button>
            );
          })}
        </div>

        {/* SCROLLABLE BODY */}
        <div className="flex-1 overflow-y-auto px-3.5 py-2.5 min-h-0 flex flex-col gap-2">
          {activeTab === 'core' && (
            <>
              {/* 6 Core Seed Swatches */}
              <div className="grid grid-cols-3 gap-1.5">
                {SEED_KEYS.map((seedKey) => {
                  const active = selectedSeed === seedKey;
                  const hexVal = workingRecipe.seeds[seedKey];
                  return (
                    <button
                      key={seedKey}
                      type="button"
                      onClick={() => setSelectedSeed(seedKey)}
                      className={cn(
                        'foundry-btn flex flex-col gap-1 rounded-[5px] border px-2 py-1.5 text-left transition-colors',
                        active
                          ? 'border-patina bg-patina-tint'
                          : 'border-rule bg-bench hover:border-rule-strong',
                      )}
                    >
                      <div className="flex items-center justify-between gap-1">
                        <span
                          className="h-3.5 w-3.5 shrink-0 rounded-[3px] border border-rule-strong"
                          style={{ backgroundColor: hexVal }}
                        />
                        <span className="font-mono text-[9.5px] uppercase text-ink-muted">
                          {hexVal.slice(1)}
                        </span>
                      </div>
                      <span className="truncate text-[11px] font-medium text-ink-primary">
                        {t(`themeStudio.seeds.${seedKey}`)}
                      </span>
                    </button>
                  );
                })}
              </div>

              {/* Contrast & Light/Dark Polarity Strip */}
              <div className="flex items-center justify-between gap-2 rounded-[5px] border border-rule bg-canvas px-2.5 py-1.5 text-[11px]">
                <div className="flex items-center gap-3 min-w-0">
                  <span className="inline-flex items-center gap-1 whitespace-nowrap">
                    <span className="text-ink-muted">{t('themeStudio.contrastText')}</span>
                    <span className={cn('font-mono font-semibold tabular-nums', contrastToneClass(textGrade))}>
                      {textContrast.toFixed(1)} {textGrade}
                    </span>
                  </span>
                  <span className="inline-flex items-center gap-1 whitespace-nowrap">
                    <span className="text-ink-muted">{t('themeStudio.contrastAccent')}</span>
                    <span className={cn('font-mono font-semibold tabular-nums', contrastToneClass(btnGrade))}>
                      {btnContrast.toFixed(1)} {btnGrade}
                    </span>
                  </span>
                </div>

                <button
                  type="button"
                  onClick={onFlipLightDark}
                  title={t('themeStudio.flipPolarity')}
                  className="foundry-btn inline-flex h-6 items-center gap-1 rounded-[4px] border border-rule bg-bench px-2 text-[10.5px] font-medium text-ink-secondary hover:border-rule-strong hover:text-ink-primary shrink-0"
                >
                  {colorScheme === 'light' ? (
                    <Moon className="h-3 w-3 text-patina" />
                  ) : (
                    <Sun className="h-3 w-3 text-brass" />
                  )}
                  <span>{colorScheme === 'light' ? t('themeStudio.toDark') : t('themeStudio.toLight')}</span>
                </button>
              </div>

              {/* Active Seed Interactive Color Lab */}
              <ColorPickerLab
                slotKey={`seed:${activeThemeId}:${selectedSeed}`}
                slotLabel={t(`themeStudio.seeds.${selectedSeed}`)}
                hex={workingRecipe.seeds[selectedSeed]}
                onChangeHex={(next, coalesceMs) => onUpdateSeed(selectedSeed, next, coalesceMs)}
              />
            </>
          )}

          {activeTab === 'grade' && (
            <div className="flex flex-col gap-3">
              <div className="rounded-[6px] border border-rule bg-bench p-3 flex flex-col gap-3">
                <div className="flex items-center justify-between gap-2">
                  <div>
                    <div className="text-[12px] font-semibold text-ink-primary">
                      {t('themeStudio.masterGradeTitle')}
                    </div>
                    <div className="text-[11px] text-ink-muted">
                      {t('themeStudio.masterGradeDesc')}
                    </div>
                  </div>
                </div>

                <div className="flex flex-col gap-2.5 border-t border-rule pt-2.5">
                  <MasterGradeSlider
                    code="R"
                    label={t('themeStudio.gradeR')}
                    value={workingRecipe.grade.r}
                    min={-60}
                    max={60}
                    gradient="linear-gradient(to right, #239db5 0%, #5c6360 50%, #e04f4f 100%)"
                    onChange={(v) => onUpdateGrade({ r: v })}
                    onReset={() => onUpdateGrade({ r: 0 }, 0)}
                  />
                  <MasterGradeSlider
                    code="G"
                    label={t('themeStudio.gradeG')}
                    value={workingRecipe.grade.g}
                    min={-60}
                    max={60}
                    gradient="linear-gradient(to right, #b6479e 0%, #5c6360 50%, #3cb86c 100%)"
                    onChange={(v) => onUpdateGrade({ g: v })}
                    onReset={() => onUpdateGrade({ g: 0 }, 0)}
                  />
                  <MasterGradeSlider
                    code="B"
                    label={t('themeStudio.gradeB')}
                    value={workingRecipe.grade.b}
                    min={-60}
                    max={60}
                    gradient="linear-gradient(to right, #c7a638 0%, #5c6360 50%, #3d7ef2 100%)"
                    onChange={(v) => onUpdateGrade({ b: v })}
                    onReset={() => onUpdateGrade({ b: 0 }, 0)}
                  />
                </div>

                <div className="flex flex-col gap-2.5 border-t border-rule pt-2.5">
                  <MasterGradeSlider
                    code="L"
                    label={t('themeStudio.gradeBrightness')}
                    value={workingRecipe.grade.brightness}
                    min={-30}
                    max={30}
                    gradient="linear-gradient(to right, #111212 0%, #737775 50%, #f4f5f2 100%)"
                    onChange={(v) => onUpdateGrade({ brightness: v })}
                    onReset={() => onUpdateGrade({ brightness: 0 }, 0)}
                  />
                  <MasterGradeSlider
                    code="S"
                    label={t('themeStudio.gradeSaturation')}
                    value={workingRecipe.grade.saturation}
                    min={-50}
                    max={50}
                    gradient="linear-gradient(to right, #6f7370 0%, #5ca394 50%, #00d4aa 100%)"
                    onChange={(v) => onUpdateGrade({ saturation: v })}
                    onReset={() => onUpdateGrade({ saturation: 0 }, 0)}
                  />
                  <MasterGradeSlider
                    code="C"
                    label={t('themeStudio.gradeContrast')}
                    value={workingRecipe.grade.contrast}
                    min={-30}
                    max={30}
                    gradient="linear-gradient(to right, #5b5e5b 0%, #2f3330 50%, #0c0d0c 100%)"
                    onChange={(v) => onUpdateGrade({ contrast: v })}
                    onReset={() => onUpdateGrade({ contrast: 0 }, 0)}
                  />
                </div>

                <div className="flex items-center gap-2 border-t border-rule pt-2.5">
                  <Button size="sm" disabled={!hasGradeChanges} onClick={onResetGrade} className="flex-1">
                    {t('themeStudio.resetGrade')}
                  </Button>
                  <Button
                    size="sm"
                    variant="primary"
                    disabled={!hasGradeChanges}
                    onClick={onBakeGrade}
                    className="flex-1"
                  >
                    {t('themeStudio.bakeGrade')}
                  </Button>
                </div>
              </div>

              {/* Resulting Core Swatches After Grading */}
              <div className="rounded-[6px] border border-rule bg-bench p-3 flex flex-col gap-2">
                <span className="text-[11px] font-medium text-ink-muted">
                  {t('themeStudio.gradedPreview')}
                </span>
                <div className="grid grid-cols-3 gap-1.5">
                  {SEED_KEYS.map((seedKey) => (
                    <div
                      key={seedKey}
                      className="flex items-center gap-1.5 rounded-[4px] border border-rule bg-canvas px-2 py-1.5"
                    >
                      <span
                        className="h-3.5 w-3.5 shrink-0 rounded-[2px] border border-rule-strong"
                        style={{ backgroundColor: gradedPreviewSeeds[seedKey] }}
                      />
                      <div className="min-w-0">
                        <div className="truncate text-[10.5px] text-ink-secondary">
                          {t(`themeStudio.seeds.${seedKey}`)}
                        </div>
                        <div className="font-mono text-[9.5px] uppercase text-ink-muted">
                          {gradedPreviewSeeds[seedKey]}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            </div>
          )}

          {activeTab === 'tokens' && (
            <>
              {/* Group filter pills */}
              <div className="flex flex-wrap items-center gap-1">
                {TOKEN_GROUPS.map((grp) => {
                  const active = selectedTokenGroup === grp.groupId;
                  return (
                    <button
                      key={grp.groupId}
                      type="button"
                      onClick={() => {
                        setSelectedTokenGroup(grp.groupId);
                        if (!grp.keys.includes(selectedToken)) {
                          setSelectedToken(grp.keys[0]);
                        }
                      }}
                      className={cn(
                        'rounded-[4px] border px-2 py-1 text-[11px] transition-colors',
                        active
                          ? 'border-patina-rule bg-patina-tint font-medium text-patina'
                          : 'border-rule bg-bench text-ink-secondary hover:text-ink-primary',
                      )}
                    >
                      {t(`themeStudio.tokenGroups.${grp.groupId}`)}
                    </button>
                  );
                })}
                {overrideCount > 0 && (
                  <button
                    type="button"
                    onClick={onClearAllOverrides}
                    className="ml-auto rounded-[4px] px-1.5 py-1 text-[10.5px] text-oxide-text hover:bg-oxide-tint"
                  >
                    {t('themeStudio.clearOverrides', { count: overrideCount })}
                  </button>
                )}
              </div>

              {/* Token rows for selected group */}
              <div className="flex flex-col gap-1 rounded-[6px] border border-rule bg-canvas p-1.5 max-h-[168px] overflow-y-auto">
                {activeGroupKeys.map((tokenKey) => {
                  const active = selectedToken === tokenKey;
                  const hexVal = tokens[tokenKey];
                  const isOverridden = Boolean(workingRecipe.overrides[tokenKey]);
                  return (
                    <div
                      key={tokenKey}
                      className={cn(
                        'flex items-center justify-between gap-2 rounded-[4px] border px-2 py-1.5 transition-colors',
                        active
                          ? 'border-patina-rule bg-patina-tint'
                          : 'border-transparent hover:bg-bench',
                      )}
                    >
                      <button
                        type="button"
                        onClick={() => setSelectedToken(tokenKey)}
                        className="flex flex-1 items-center gap-2 min-w-0 text-left"
                      >
                        <span
                          className="h-4 w-4 shrink-0 rounded-[3px] border border-rule-strong"
                          style={{ backgroundColor: hexVal }}
                        />
                        <span className="truncate font-mono text-[11px] text-ink-primary">
                          {tokenKey}
                        </span>
                      </button>
                      <div className="flex items-center gap-1.5 shrink-0">
                        <span className="font-mono text-[10.5px] uppercase text-ink-muted">
                          {hexVal}
                        </span>
                        {isOverridden && (
                          <button
                            type="button"
                            onClick={() => onClearTokenOverride(tokenKey)}
                            title={t('themeStudio.resetTokenAuto')}
                            aria-label={t('themeStudio.resetTokenAuto')}
                            className="inline-flex h-5 w-5 items-center justify-center rounded-[3px] text-patina hover:bg-hover"
                          >
                            <RotateCcw className="h-3 w-3" />
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>

              {/* Precision Picker for Active Token */}
              <ColorPickerLab
                slotKey={`token:${activeThemeId}:${selectedToken}`}
                slotLabel={selectedToken}
                hex={tokens[selectedToken]}
                onChangeHex={(next, coalesceMs) =>
                  onSetTokenOverride(selectedToken, next, coalesceMs)
                }
              />
            </>
          )}
        </div>

        {/* STICKY FOOTER */}
        <footer className="flex items-center justify-between gap-2 border-t border-rule bg-canvas/80 px-3.5 py-2.5 shrink-0">
          <Button size="sm" onClick={onPreviewBanner}>
            <Bell className="h-3.5 w-3.5" />
            {t('themeStudio.previewBanner')}
          </Button>
          <Button
            size="sm"
            variant="primary"
            onClick={() => {
              setImportError(null);
              setTransferOpen(true);
            }}
          >
            <Code2 className="h-3.5 w-3.5" />
            {t('themeStudio.exportImport')}
          </Button>
        </footer>
      </aside>

      {/* EXPORT / IMPORT MODAL */}
      <FoundryModal
        open={transferOpen}
        onOpenChange={setTransferOpen}
        title={t('themeStudio.transferTitle')}
        description={t('themeStudio.transferDesc')}
        maxWidthClass="max-w-[600px]"
      >
        <div className="flex flex-col gap-3">
          <div className="inline-flex rounded-[4px] border border-rule bg-rail p-0.5 self-start">
            {(
              [
                { id: 'css', label: t('themeStudio.transferCss') },
                { id: 'json', label: t('themeStudio.transferJson') },
                { id: 'import', label: t('themeStudio.transferImport') },
              ] as const
            ).map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => {
                  setTransferTab(item.id);
                  setImportError(null);
                }}
                className={cn(
                  'rounded-[3px] px-3 py-1 text-[12px] font-medium transition-colors',
                  transferTab === item.id
                    ? 'bg-elevated text-ink-primary'
                    : 'text-ink-muted hover:text-ink-secondary',
                )}
              >
                {item.label}
              </button>
            ))}
          </div>

          {transferTab === 'css' && (
            <div className="flex flex-col gap-2">
              <pre className="max-h-[300px] overflow-auto rounded-[4px] border border-rule bg-canvas p-3 font-mono text-[11.5px] leading-relaxed text-ink-primary select-all">
                {cssOutput}
              </pre>
              <div className="flex justify-end">
                <Button size="sm" variant="primary" onClick={() => void handleCopyTransfer(cssOutput)}>
                  {copiedTransfer ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  {copiedTransfer ? t('app.copied') : t('themeStudio.copyCss')}
                </Button>
              </div>
            </div>
          )}

          {transferTab === 'json' && (
            <div className="flex flex-col gap-2">
              <pre className="max-h-[300px] overflow-auto rounded-[4px] border border-rule bg-canvas p-3 font-mono text-[11.5px] leading-relaxed text-ink-primary select-all">
                {jsonOutput}
              </pre>
              <div className="flex justify-end gap-2">
                <Button size="sm" onClick={handleDownloadJson}>
                  <Download className="h-3.5 w-3.5" />
                  {t('themeStudio.downloadJson')}
                </Button>
                <Button size="sm" variant="primary" onClick={() => void handleCopyTransfer(jsonOutput)}>
                  {copiedTransfer ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  {copiedTransfer ? t('app.copied') : t('themeStudio.copyJson')}
                </Button>
              </div>
            </div>
          )}

          {transferTab === 'import' && (
            <div className="flex flex-col gap-2">
              <textarea
                rows={10}
                value={importDraft}
                onChange={(ev) => {
                  setImportDraft(ev.target.value);
                  setImportError(null);
                }}
                placeholder={t('themeStudio.importPlaceholder')}
                className="w-full rounded-[4px] border border-rule bg-canvas p-2.5 font-mono text-[11.5px] text-ink-primary placeholder:text-ink-muted focus:border-patina focus:outline-none"
              />
              {importError && (
                <div className="rounded-[4px] border border-oxide-rule bg-oxide-tint px-3 py-2 text-[12px] text-oxide-text">
                  {importError}
                </div>
              )}
              <div className="flex justify-end">
                <Button
                  size="sm"
                  variant="primary"
                  disabled={!importDraft.trim()}
                  onClick={handleApplyImport}
                >
                  <Upload className="h-3.5 w-3.5" />
                  {t('themeStudio.applyImport')}
                </Button>
              </div>
            </div>
          )}
        </div>
      </FoundryModal>
    </>
  );
}
