import { Check, ChevronDown, ChevronRight, Plus, RefreshCw, Search, X } from 'lucide-react';
import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import type { ProviderModelSpec, ProviderSpec } from '../../api/types';
import {
  type DiscoveredModelsCache,
  getCachedDiscoveredModels,
  loadDiscoveredModelsCache,
  normalizeProviderBaseUrl,
  saveDiscoveredModelsCache,
} from '../../lib/discoveredModelsCache';
import { formatInteger } from '../../lib/format';
import { Button, Input, Select, StatusPill, Switch, cn } from '../ui/Primitives';

interface ProbeFeedback {
  ok: boolean;
  text: string;
}

const ARM_CONFIRM_TIMEOUT_MS = 4000;
const MAX_VISIBLE_MODEL_RESULTS = 150;
const REASONING_EFFORT_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,31}$/;

interface ContextWindowPreset {
  label: string;
  value: number;
  maxOutput: number;
}

const CONTEXT_WINDOW_PRESETS: ReadonlyArray<ContextWindowPreset> = [
  { label: '100K', value: 100_000, maxOutput: 16_000 },
  { label: '272K', value: 272_000, maxOutput: 32_000 },
  { label: '1M', value: 1_000_000, maxOutput: 128_000 },
];

const REASONING_EFFORT_PRESETS = [
  { value: 'none', label: 'None' },
  { value: 'low', label: 'Low' },
  { value: 'medium', label: 'Medium' },
  { value: 'high', label: 'High' },
  { value: 'xhigh', label: 'X-High' },
  { value: 'max', label: 'Max' },
] as const;

const PRESET_EFFORT_ORDER: readonly string[] = REASONING_EFFORT_PRESETS.map((p) => p.value);
const PRESET_EFFORT_SET = new Set<string>(PRESET_EFFORT_ORDER);

function normalizeReasoningEffortToken(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return '';
  const lower = trimmed.toLowerCase();
  if (lower === 'x-high') return 'xhigh';
  if (PRESET_EFFORT_SET.has(lower)) return lower;
  return trimmed;
}

function orderReasoningEfforts(efforts: string[]): string[] {
  const unique: string[] = [];
  const seen = new Set<string>();
  for (const item of efforts) {
    if (!item || seen.has(item)) continue;
    seen.add(item);
    unique.push(item);
  }
  const presets = PRESET_EFFORT_ORDER.filter((p) => seen.has(p));
  const custom = unique.filter((e) => !PRESET_EFFORT_SET.has(e));
  return [...presets, ...custom].slice(0, 16);
}

interface PopoverPosition {
  placement: 'bottom' | 'top';
  style: React.CSSProperties;
}

function useAnchoredPopover({
  open,
  anchorRef,
  popoverRef,
  onClose,
  minWidth,
  maxWidth,
  estimatedHeight,
}: {
  open: boolean;
  anchorRef: React.RefObject<HTMLElement | null>;
  popoverRef: React.RefObject<HTMLElement | null>;
  onClose: (reason?: 'outside' | 'escape') => void;
  minWidth: number;
  maxWidth: number;
  estimatedHeight: number;
}): PopoverPosition | null {
  const [pos, setPos] = useState<PopoverPosition | null>(null);

  const recompute = useCallback(() => {
    const anchor = anchorRef.current;
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 800;
    const width = Math.min(maxWidth, Math.max(minWidth, Math.round(rect.width)), Math.max(180, vw - 16));
    const spaceBelow = vh - rect.bottom;
    const spaceAbove = rect.top;
    const placement: 'bottom' | 'top' =
      spaceBelow < estimatedHeight && spaceAbove > spaceBelow ? 'top' : 'bottom';
    const left = Math.max(8, Math.min(rect.left, vw - width - 8));
    const style: React.CSSProperties =
      placement === 'bottom'
        ? { top: Math.round(rect.bottom + 4), left: Math.round(left), width }
        : { bottom: Math.round(vh - rect.top + 4), left: Math.round(left), width };
    setPos({ placement, style });
  }, [anchorRef, estimatedHeight, maxWidth, minWidth]);

  useLayoutEffect(() => {
    if (!open) {
      setPos(null);
      return undefined;
    }
    recompute();
    window.addEventListener('resize', recompute);
    window.addEventListener('scroll', recompute, true);
    return () => {
      window.removeEventListener('resize', recompute);
      window.removeEventListener('scroll', recompute, true);
    };
  }, [open, recompute]);

  useEffect(() => {
    if (!open) return undefined;
    const handlePointerDown = (ev: PointerEvent) => {
      const target = ev.target as Node | null;
      if (!target) return;
      if (anchorRef.current?.contains(target) || popoverRef.current?.contains(target)) return;
      onClose('outside');
    };
    const handleKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        ev.stopPropagation();
        onClose('escape');
      }
    };
    document.addEventListener('pointerdown', handlePointerDown, true);
    document.addEventListener('keydown', handleKeyDown, true);
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown, true);
      document.removeEventListener('keydown', handleKeyDown, true);
    };
  }, [anchorRef, onClose, open, popoverRef]);

  return pos;
}

function ConfirmRemoveButton({
  label,
  confirmLabel,
  idleHint,
  confirmHint,
  disabled,
  onConfirm,
}: {
  label: string;
  confirmLabel: string;
  idleHint: string;
  confirmHint: string;
  disabled: boolean;
  onConfirm: () => void;
}) {
  const [armed, setArmed] = useState(false);
  const btnRef = useRef<HTMLButtonElement | null>(null);
  const timerRef = useRef<number | null>(null);

  const disarm = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    setArmed(false);
  }, []);

  const arm = useCallback(() => {
    if (disabled) return;
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
    setArmed(true);
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null;
      setArmed(false);
    }, ARM_CONFIRM_TIMEOUT_MS);
  }, [disabled]);

  useEffect(() => {
    if (disabled) disarm();
  }, [disabled, disarm]);

  useEffect(() => disarm, [disarm]);

  useEffect(() => {
    if (!armed) return undefined;
    const handleOutside = (ev: PointerEvent) => {
      const target = ev.target as Node | null;
      if (target && btnRef.current?.contains(target)) return;
      disarm();
    };
    const handleFocusIn = (ev: FocusEvent) => {
      const target = ev.target as Node | null;
      if (target && btnRef.current?.contains(target)) return;
      disarm();
    };
    const handleEsc = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') disarm();
    };
    document.addEventListener('pointerdown', handleOutside, true);
    document.addEventListener('focusin', handleFocusIn, true);
    document.addEventListener('keydown', handleEsc, true);
    return () => {
      document.removeEventListener('pointerdown', handleOutside, true);
      document.removeEventListener('focusin', handleFocusIn, true);
      document.removeEventListener('keydown', handleEsc, true);
    };
  }, [armed, disarm]);

  return (
    <Button
      ref={btnRef}
      size="sm"
      variant="danger"
      disabled={disabled}
      title={armed ? confirmHint : idleHint}
      aria-label={armed ? confirmLabel : label}
      data-armed={armed ? 'true' : 'false'}
      className={cn(
        armed &&
          'bg-oxide border-oxide text-white font-semibold hover:bg-oxide hover:border-oxide hover:brightness-95',
      )}
      onClick={() => {
        if (disabled) return;
        if (!armed) {
          arm();
          return;
        }
        disarm();
        onConfirm();
      }}
    >
      {armed ? confirmLabel : label}
    </Button>
  );
}

function ModelIdCombobox({
  value,
  onChange,
  discoveredModels,
  existingModelIds,
  isReading,
  readError,
  onReadModels,
}: {
  value: string;
  onChange: (next: string) => void;
  discoveredModels: string[];
  existingModelIds: string[];
  isReading: boolean;
  readError?: string | null;
  onReadModels: () => Promise<void> | void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [activeIdx, setActiveIdx] = useState(0);
  const anchorRef = useRef<HTMLDivElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const optionRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const openRef = useRef(open);
  const queryRef = useRef(query);
  const discoveredModelsRef = useRef(discoveredModels);
  const onChangeRef = useRef(onChange);
  const prevDiscoveredCountRef = useRef(discoveredModels.length);

  openRef.current = open;
  queryRef.current = query;
  discoveredModelsRef.current = discoveredModels;
  onChangeRef.current = onChange;

  const isSearchMode = open && discoveredModels.length > 0;
  const trimmedQuery = query.trim();

  const existingSet = useMemo(() => new Set(existingModelIds), [existingModelIds]);

  const filteredModels = useMemo(() => {
    const rawLower = query.trim().toLowerCase();
    const tokens = rawLower.split(/\s+/).filter(Boolean);
    if (tokens.length === 0) return discoveredModels;
    const matched = discoveredModels.filter((mid) => {
      const lower = mid.toLowerCase();
      return tokens.every((tok) => lower.includes(tok));
    });
    return matched.sort((a, b) => {
      const al = a.toLowerCase();
      const bl = b.toLowerCase();
      const aRank = al === rawLower ? 0 : al.startsWith(rawLower) ? 1 : 2;
      const bRank = bl === rawLower ? 0 : bl.startsWith(rawLower) ? 1 : 2;
      if (aRank !== bRank) return aRank - bRank;
      return al.localeCompare(bl);
    });
  }, [discoveredModels, query]);

  const filteredModelsRef = useRef(filteredModels);
  filteredModelsRef.current = filteredModels;

  const visibleModels = useMemo(
    () => filteredModels.slice(0, MAX_VISIBLE_MODEL_RESULTS),
    [filteredModels],
  );

  const canUseCustomQuery =
    isSearchMode &&
    trimmedQuery.length > 0 &&
    !/\s/.test(trimmedQuery) &&
    !discoveredModels.includes(trimmedQuery);

  const openDropdown = useCallback(() => {
    if (openRef.current) return;
    openRef.current = true;
    setOpen(true);
    setQuery('');
    setActiveIdx(0);
  }, []);

  const cancelAndClose = useCallback(() => {
    openRef.current = false;
    setOpen(false);
    setQuery('');
  }, []);

  const closeWithCommit = useCallback(() => {
    if (openRef.current && discoveredModelsRef.current.length > 0) {
      const trimmed = queryRef.current.trim();
      if (trimmed && !/\s/.test(trimmed)) {
        if (
          discoveredModelsRef.current.includes(trimmed) ||
          filteredModelsRef.current.length === 0
        ) {
          onChangeRef.current(trimmed);
        }
      }
    }
    openRef.current = false;
    setOpen(false);
    setQuery('');
  }, []);

  const handlePopoverClose = useCallback(
    (reason?: 'outside' | 'escape') => {
      if (reason === 'escape') {
        cancelAndClose();
      } else {
        closeWithCommit();
      }
    },
    [cancelAndClose, closeWithCommit],
  );

  const pos = useAnchoredPopover({
    open,
    anchorRef,
    popoverRef,
    onClose: handlePopoverClose,
    minWidth: 300,
    maxWidth: 420,
    estimatedHeight: 310,
  });

  useEffect(() => {
    const prevCount = prevDiscoveredCountRef.current;
    prevDiscoveredCountRef.current = discoveredModels.length;
    if (open && prevCount === 0 && discoveredModels.length > 0) {
      setQuery('');
      setActiveIdx(0);
      window.requestAnimationFrame(() => {
        inputRef.current?.focus();
      });
    }
  }, [discoveredModels.length, open]);

  useEffect(() => {
    setActiveIdx(0);
  }, [query, discoveredModels]);

  useEffect(() => {
    if (!open || visibleModels.length === 0) return;
    const el = optionRefs.current[activeIdx];
    if (el && typeof el.scrollIntoView === 'function') {
      el.scrollIntoView({ block: 'nearest' });
    }
  }, [activeIdx, open, visibleModels.length]);

  const selectModel = useCallback((mid: string) => {
    onChangeRef.current(mid);
    openRef.current = false;
    setOpen(false);
    setQuery('');
  }, []);

  return (
    <div
      ref={anchorRef}
      className="flex h-7 w-full min-w-[190px] items-center rounded-[4px] border border-rule bg-canvas focus-within:border-patina transition-colors"
    >
      {isSearchMode && <Search className="ml-2 h-3 w-3 shrink-0 text-patina" />}
      <input
        ref={inputRef}
        type="text"
        role="combobox"
        aria-label={t('settings.modelId')}
        aria-expanded={open}
        aria-autocomplete="list"
        value={isSearchMode ? query : value}
        placeholder={isSearchMode ? t('settings.modelPickerSearchPlaceholder') : undefined}
        onFocus={() => openDropdown()}
        onClick={() => openDropdown()}
        onChange={(e) => {
          const nextVal = e.target.value;
          if (isSearchMode) {
            setQuery(nextVal);
            return;
          }
          if (discoveredModels.length > 0) {
            openRef.current = true;
            setOpen(true);
            setQuery(nextVal);
            setActiveIdx(0);
            return;
          }
          onChange(nextVal);
        }}
        onKeyDown={(e) => {
          if (e.key === 'ArrowDown') {
            e.preventDefault();
            if (!open) {
              openDropdown();
            } else if (visibleModels.length > 0) {
              setActiveIdx((i) => Math.min(i + 1, visibleModels.length - 1));
            }
          } else if (e.key === 'ArrowUp') {
            if (open && visibleModels.length > 0) {
              e.preventDefault();
              setActiveIdx((i) => Math.max(i - 1, 0));
            }
          } else if (e.key === 'Enter' && open && isSearchMode) {
            e.preventDefault();
            if (visibleModels[activeIdx]) {
              selectModel(visibleModels[activeIdx]);
            } else if (trimmedQuery && !/\s/.test(trimmedQuery)) {
              selectModel(trimmedQuery);
            }
          } else if (e.key === 'Escape' && open) {
            e.preventDefault();
            e.stopPropagation();
            cancelAndClose();
          } else if (e.key === 'Tab' && open) {
            closeWithCommit();
          }
        }}
        className={cn(
          'h-full min-w-0 flex-1 bg-transparent font-mono text-[11.5px] text-ink-primary placeholder:text-ink-muted focus:outline-none',
          isSearchMode ? 'pl-1.5 pr-1' : 'px-2',
        )}
      />
      {isSearchMode && query && (
        <button
          type="button"
          aria-label={t('app.close')}
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => {
            setQuery('');
            inputRef.current?.focus();
          }}
          className="mr-1 inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-[3px] text-ink-muted hover:bg-hover hover:text-ink-primary"
        >
          <X className="h-3 w-3" />
        </button>
      )}
      <button
        type="button"
        aria-label={t('settings.modelPickerToggle')}
        aria-expanded={open}
        aria-haspopup="listbox"
        title={t('settings.modelPickerToggle')}
        onMouseDown={(e) => e.preventDefault()}
        onClick={() => {
          if (open) {
            closeWithCommit();
          } else {
            openDropdown();
            window.requestAnimationFrame(() => {
              inputRef.current?.focus();
            });
          }
        }}
        className={cn(
          'inline-flex h-full w-7 shrink-0 items-center justify-center border-l border-rule/80 text-ink-muted hover:bg-hover hover:text-ink-primary transition-colors',
          open && 'bg-hover text-ink-primary',
        )}
      >
        <ChevronDown
          className={cn('h-3.5 w-3.5 transition-transform duration-150', open && 'rotate-180')}
        />
      </button>

      {open &&
        pos &&
        createPortal(
          <div
            ref={popoverRef}
            data-placement={pos.placement}
            style={pos.style}
            className="foundry-combobox-popover fixed z-50 flex flex-col overflow-hidden rounded-[6px] border border-rule-strong bg-bench text-ink-primary shadow-xl"
          >
            {/* Model list / empty state */}
            {discoveredModels.length === 0 ? (
              <div className="flex flex-col items-start gap-2.5 px-3 py-3.5 text-[12px] text-ink-secondary">
                <p className="m-0 leading-relaxed">{t('settings.modelPickerEmpty')}</p>
                {readError && (
                  <p className="m-0 font-mono text-[11px] leading-relaxed text-oxide-text break-words">
                    {readError}
                  </p>
                )}
                <Button
                  size="sm"
                  variant="primary"
                  disabled={isReading}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => void onReadModels()}
                >
                  <RefreshCw className={cn('h-3.5 w-3.5', isReading && 'animate-spin')} />
                  {isReading ? t('settings.readingModels') : t('settings.modelPickerReadNow')}
                </Button>
              </div>
            ) : visibleModels.length === 0 ? (
              <div className="flex flex-col items-start gap-2 px-3 py-3.5 text-[12px] text-ink-muted leading-relaxed">
                <p className="m-0">{t('settings.modelPickerNoMatch', { query: trimmedQuery })}</p>
                {canUseCustomQuery && (
                  <button
                    type="button"
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => selectModel(trimmedQuery)}
                    className="inline-flex max-w-full items-center gap-1.5 rounded-[4px] border border-patina-rule bg-patina-tint px-2 py-1 font-mono text-[11.5px] text-patina hover:brightness-110 transition-colors"
                  >
                    <span className="truncate">
                      {t('settings.modelPickerUseCustom', { id: trimmedQuery })}
                    </span>
                  </button>
                )}
              </div>
            ) : (
              <div role="listbox" className="max-h-[240px] overflow-y-auto py-1">
                {visibleModels.map((mid, idx) => {
                  const isSelected = mid === value;
                  const isAddedElsewhere = existingSet.has(mid) && !isSelected;
                  const isHighlighted = idx === activeIdx;
                  return (
                    <button
                      key={mid}
                      ref={(el) => {
                        optionRefs.current[idx] = el;
                      }}
                      type="button"
                      role="option"
                      aria-selected={isSelected}
                      onMouseDown={(e) => e.preventDefault()}
                      onMouseEnter={() => setActiveIdx(idx)}
                      onClick={() => selectModel(mid)}
                      className={cn(
                        'flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-left font-mono text-[11.5px] transition-colors',
                        isHighlighted && 'bg-hover',
                        isSelected
                          ? 'text-patina font-semibold'
                          : 'text-ink-primary',
                      )}
                    >
                      <span className="flex min-w-0 items-center gap-1.5">
                        <Check
                          className={cn(
                            'h-3.5 w-3.5 shrink-0',
                            isSelected ? 'opacity-100 text-patina' : 'opacity-0',
                          )}
                        />
                        <span className="truncate" title={mid}>
                          {mid}
                        </span>
                      </span>
                      {isAddedElsewhere && (
                        <span className="shrink-0 rounded-[3px] border border-rule bg-canvas px-1.5 py-0.5 font-sans text-[10px] text-ink-muted">
                          {t('settings.modelPickerAdded')}
                        </span>
                      )}
                    </button>
                  );
                })}
                {canUseCustomQuery && (
                  <button
                    type="button"
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => selectModel(trimmedQuery)}
                    className="mt-1 flex w-full items-center gap-1.5 border-t border-rule/60 px-3 py-1.5 text-left font-mono text-[11.5px] text-patina hover:bg-hover transition-colors"
                  >
                    <span className="truncate">
                      {t('settings.modelPickerUseCustom', { id: trimmedQuery })}
                    </span>
                  </button>
                )}
                {filteredModels.length > MAX_VISIBLE_MODEL_RESULTS && (
                  <div className="border-t border-rule/60 px-3 py-1.5 text-[11px] text-ink-muted">
                    {t('settings.modelPickerMoreHint', { limit: MAX_VISIBLE_MODEL_RESULTS })}
                  </div>
                )}
              </div>
            )}

            {/* Footer bar when models are loaded */}
            {discoveredModels.length > 0 && (
              <div className="flex items-center justify-between gap-2 border-t border-rule bg-canvas/60 px-2.5 py-1.5">
                <span className="font-mono text-[10.5px] text-ink-muted tabular-nums">
                  {t('settings.modelPickerCount', {
                    shown: filteredModels.length,
                    total: discoveredModels.length,
                  })}
                </span>
                <button
                  type="button"
                  disabled={isReading}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => void onReadModels()}
                  className="inline-flex items-center gap-1 rounded-[3px] px-1.5 py-0.5 text-[11px] text-ink-secondary hover:bg-hover hover:text-ink-primary disabled:opacity-50"
                >
                  <RefreshCw className={cn('h-3 w-3', isReading && 'animate-spin')} />
                  <span>
                    {isReading ? t('settings.readingModels') : t('settings.modelPickerRefresh')}
                  </span>
                </button>
              </div>
            )}
          </div>,
          document.body,
        )}
    </div>
  );
}

function ContextWindowCombobox({
  value,
  onChange,
  onSelectPreset,
}: {
  value: number;
  onChange: (next: number) => void;
  onSelectPreset: (preset: ContextWindowPreset) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const anchorRef = useRef<HTMLDivElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  const close = useCallback(() => setOpen(false), []);
  const pos = useAnchoredPopover({
    open,
    anchorRef,
    popoverRef,
    onClose: close,
    minWidth: 236,
    maxWidth: 280,
    estimatedHeight: 152,
  });

  return (
    <div
      ref={anchorRef}
      className="flex h-7 w-[134px] items-center rounded-[4px] border border-rule bg-canvas focus-within:border-patina transition-colors"
    >
      <input
        type="number"
        min={1}
        max={100_000_000}
        value={value}
        aria-label={t('settings.contextWindow')}
        onChange={(e) => onChange(Math.max(1, Number(e.target.value) || 1))}
        className="h-full min-w-0 flex-1 bg-transparent px-2 font-mono text-[11.5px] tabular-nums text-ink-primary focus:outline-none"
      />
      <button
        type="button"
        aria-label={t('settings.contextWindowPresets')}
        aria-expanded={open}
        aria-haspopup="listbox"
        title={t('settings.contextWindowPresets')}
        onClick={() => setOpen((prev) => !prev)}
        className={cn(
          'inline-flex h-full w-6 shrink-0 items-center justify-center border-l border-rule/80 text-ink-muted hover:bg-hover hover:text-ink-primary transition-colors',
          open && 'bg-hover text-ink-primary',
        )}
      >
        <ChevronDown
          className={cn('h-3.5 w-3.5 transition-transform duration-150', open && 'rotate-180')}
        />
      </button>

      {open &&
        pos &&
        createPortal(
          <div
            ref={popoverRef}
            data-placement={pos.placement}
            style={pos.style}
            className="foundry-combobox-popover fixed z-50 flex flex-col overflow-hidden rounded-[6px] border border-rule-strong bg-bench text-ink-primary shadow-xl"
          >
            <div className="border-b border-rule bg-canvas/60 px-2.5 py-1.5 text-[10.5px] font-medium text-ink-muted">
              {t('settings.contextWindowPresetsTitle')}
            </div>
            <div
              role="listbox"
              aria-label={t('settings.contextWindowPresetsTitle')}
              className="max-h-[312px] overflow-y-auto py-1"
            >
              {CONTEXT_WINDOW_PRESETS.map((preset) => {
                const isSelected = value === preset.value;
                return (
                  <button
                    key={preset.value}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    onClick={() => {
                      onSelectPreset(preset);
                      setOpen(false);
                    }}
                    className={cn(
                      'flex w-full items-center justify-between gap-3 px-2.5 py-1.5 text-left font-mono text-[11.5px] hover:bg-hover transition-colors',
                      isSelected ? 'text-patina font-semibold bg-patina-tint/60' : 'text-ink-primary',
                    )}
                  >
                    <span className="flex items-center gap-1.5">
                      <Check
                        className={cn(
                          'h-3 w-3 shrink-0',
                          isSelected ? 'opacity-100 text-patina' : 'opacity-0',
                        )}
                      />
                      <span>{preset.label}</span>
                    </span>
                    <span className="text-[11px] text-ink-muted tabular-nums">
                      {t('settings.contextWindowPresetOutput', {
                        maxOutput: formatInteger(preset.maxOutput),
                      })}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}

function ReasoningEffortsEditor({
  value,
  onChange,
}: {
  value: string[];
  onChange: (next: string[]) => void;
}) {
  const { t } = useTranslation();
  const [customOpen, setCustomOpen] = useState(false);
  const [customDraft, setCustomDraft] = useState('');
  const [customInvalid, setCustomInvalid] = useState(false);
  const customBoxRef = useRef<HTMLDivElement | null>(null);
  const customInputRef = useRef<HTMLInputElement | null>(null);

  const activeSet = useMemo(() => new Set(value), [value]);
  const customValues = useMemo(
    () => value.filter((e) => !PRESET_EFFORT_SET.has(e)),
    [value],
  );

  useEffect(() => {
    if (customOpen) {
      customInputRef.current?.focus();
    }
  }, [customOpen]);

  const toggleEffort = useCallback(
    (effort: string) => {
      if (activeSet.has(effort)) {
        onChange(value.filter((item) => item !== effort));
      } else {
        onChange(orderReasoningEfforts([...value, effort]));
      }
    },
    [activeSet, onChange, value],
  );

  const closeCustom = useCallback(() => {
    setCustomOpen(false);
    setCustomDraft('');
    setCustomInvalid(false);
  }, []);

  const commitCustom = useCallback(
    (fromBlur = false) => {
      const rawParts = customDraft
        .split(',')
        .map(normalizeReasoningEffortToken)
        .filter(Boolean);
      if (rawParts.length === 0) {
        closeCustom();
        return;
      }
      if (rawParts.some((part) => !REASONING_EFFORT_RE.test(part))) {
        setCustomInvalid(true);
        if (!fromBlur) {
          customInputRef.current?.focus();
        }
        return;
      }
      onChange(orderReasoningEfforts([...value, ...rawParts]));
      closeCustom();
    },
    [closeCustom, customDraft, onChange, value],
  );

  return (
    <div className="flex flex-wrap items-center gap-1 min-w-[260px]">
      {REASONING_EFFORT_PRESETS.map((preset) => {
        const active = activeSet.has(preset.value);
        return (
          <button
            key={preset.value}
            type="button"
            aria-pressed={active}
            onClick={() => toggleEffort(preset.value)}
            className={cn(
              'foundry-effort-chip inline-flex h-6 items-center rounded-[4px] border px-2 font-mono text-[11px] leading-none select-none',
              active
                ? 'bg-patina border-patina text-patina-ink font-semibold'
                : 'bg-canvas border-rule text-ink-muted hover:border-rule-strong hover:text-ink-primary',
            )}
          >
            {preset.label}
          </button>
        );
      })}

      {customValues.map((effort) => (
        <button
          key={effort}
          type="button"
          aria-pressed="true"
          aria-label={t('settings.reasoningCustomRemove', { effort })}
          title={t('settings.reasoningCustomRemove', { effort })}
          onClick={() => toggleEffort(effort)}
          className="foundry-effort-chip inline-flex h-6 items-center gap-1 rounded-[4px] border border-patina-rule bg-patina-tint px-2 font-mono text-[11px] font-medium leading-none text-patina hover:border-oxide-rule hover:bg-oxide-tint hover:text-oxide-text select-none"
        >
          <span>{effort}</span>
          <X className="h-3 w-3 opacity-80" />
        </button>
      ))}

      {!customOpen ? (
        <button
          type="button"
          aria-label={t('settings.reasoningCustomAdd')}
          title={t('settings.reasoningCustomAdd')}
          disabled={value.length >= 16}
          onClick={() => {
            setCustomInvalid(false);
            setCustomDraft('');
            setCustomOpen(true);
          }}
          className="foundry-effort-chip inline-flex h-6 w-6 items-center justify-center rounded-[4px] border border-dashed border-rule-strong bg-canvas text-ink-muted hover:border-patina hover:text-patina disabled:opacity-40 disabled:cursor-not-allowed"
        >
          <Plus className="h-3.5 w-3.5" />
        </button>
      ) : (
        <div
          ref={customBoxRef}
          className={cn(
            'inline-flex h-6 items-center overflow-hidden rounded-[4px] border bg-canvas',
            customInvalid ? 'border-oxide' : 'border-patina',
          )}
        >
          <input
            ref={customInputRef}
            type="text"
            value={customDraft}
            placeholder={t('settings.reasoningCustomPlaceholder')}
            aria-label={t('settings.reasoningCustomAdd')}
            aria-invalid={customInvalid}
            title={
              customInvalid
                ? t('settings.reasoningCustomInvalid')
                : t('settings.reasoningCustomAdd')
            }
            onChange={(e) => {
              setCustomDraft(e.target.value);
              if (customInvalid) setCustomInvalid(false);
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                commitCustom();
              } else if (e.key === 'Escape') {
                e.preventDefault();
                closeCustom();
              }
            }}
            onBlur={(e) => {
              if (customBoxRef.current?.contains(e.relatedTarget as Node | null)) return;
              if (!customDraft.trim()) {
                closeCustom();
              } else {
                commitCustom(true);
              }
            }}
            className="h-full w-[92px] bg-transparent px-1.5 font-mono text-[11px] text-ink-primary placeholder:text-ink-muted focus:outline-none"
          />
          <button
            type="button"
            aria-label={t('settings.reasoningCustomConfirm')}
            title={t('settings.reasoningCustomConfirm')}
            onClick={() => commitCustom(false)}
            className="inline-flex h-full w-6 shrink-0 items-center justify-center border-l border-rule/70 text-patina hover:bg-patina-tint"
          >
            <Check className="h-3 w-3" />
          </button>
        </div>
      )}
    </div>
  );
}

function ProviderCardBody({
  stateKey,
  children,
}: {
  stateKey: string;
  children: React.ReactNode;
}) {
  const innerRef = useRef<HTMLDivElement | null>(null);
  const [height, setHeight] = useState<number | null>(null);

  useLayoutEffect(() => {
    const el = innerRef.current;
    if (!el) return undefined;
    const measure = () => {
      const next = Math.ceil(el.getBoundingClientRect().height);
      setHeight((prev) => (prev === next ? prev : next));
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [stateKey]);

  return (
    <div
      className="foundry-disclosure-body"
      style={height === null ? undefined : { height: `${height}px` }}
    >
      <div ref={innerRef}>
        <div key={stateKey} className="foundry-disclosure-pane">
          {children}
        </div>
      </div>
    </div>
  );
}

export type ProviderChangeMeta =
  | { kind: 'remove-provider'; providerId: string }
  | { kind: 'remove-model'; providerId: string; modelId: string }
  | { kind: 'rename-provider'; fromId: string; toId: string }
  | { kind: 'rename-model'; providerId: string; fromModelId: string; toModelId: string };

function renameRecordKey<T>(record: Record<string, T>, fromKey: string, toKey: string): Record<string, T> {
  if (!(fromKey in record) || fromKey === toKey) return record;
  const next = { ...record };
  next[toKey] = next[fromKey];
  delete next[fromKey];
  return next;
}

function omitRecordKey<T>(record: Record<string, T>, key: string): Record<string, T> {
  if (!(key in record)) return record;
  const next = { ...record };
  delete next[key];
  return next;
}

export function ProvidersTab({
  providers,
  onChangeProviders,
  onNotify,
}: {
  providers: ProviderSpec[];
  onChangeProviders: (next: ProviderSpec[], meta?: ProviderChangeMeta) => void;
  onNotify: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState<Record<string, boolean>>(() => {
    const init: Record<string, boolean> = {};
    if (providers[0]) init[providers[0].id] = true;
    return init;
  });
  const [editingModel, setEditingModel] = useState<{ pIdx: number; mIdx: number } | null>(null);
  const [probingMode, setProbingMode] = useState<Record<string, 'read' | 'test'>>({});
  const [probeResults, setProbeResults] = useState<Record<string, ProbeFeedback>>({});
  const [discoveredModels, setDiscoveredModels] = useState<DiscoveredModelsCache>(() =>
    loadDiscoveredModelsCache(),
  );
  const discoveredModelsRef = useRef(discoveredModels);
  discoveredModelsRef.current = discoveredModels;

  const updateDiscoveredModels = useCallback(
    (updater: (prev: DiscoveredModelsCache) => DiscoveredModelsCache) => {
      const prev = discoveredModelsRef.current;
      const next = updater(prev);
      if (next === prev) return;
      discoveredModelsRef.current = next;
      saveDiscoveredModelsCache(next);
      setDiscoveredModels(next);
    },
    [],
  );

  function updateProvider(pIdx: number, patch: Partial<ProviderSpec>, meta?: ProviderChangeMeta) {
    const prev = providers[pIdx];
    let resolvedMeta = meta;
    if (!resolvedMeta && patch.id !== undefined) {
      const fromId = prev.id.trim();
      const toId = patch.id.trim();
      if (
        fromId &&
        toId &&
        fromId !== toId &&
        !providers.some((p, idx) => idx !== pIdx && p.id.trim() === toId)
      ) {
        resolvedMeta = { kind: 'rename-provider', fromId, toId };
      }
      if (patch.id !== prev.id) {
        const nextId = patch.id;
        setExpanded((curr) => {
          const wasOpen = Boolean(curr[prev.id] ?? pIdx === 0);
          const nextExpanded = { ...curr };
          delete nextExpanded[prev.id];
          nextExpanded[nextId] = wasOpen;
          return nextExpanded;
        });
        updateDiscoveredModels((curr) => renameRecordKey(curr, prev.id, nextId));
        setProbeResults((curr) => renameRecordKey(curr, prev.id, nextId));
        setProbingMode((curr) => renameRecordKey(curr, prev.id, nextId));
      }
    }
    onChangeProviders(
      providers.map((p, idx) => (idx === pIdx ? { ...p, ...patch } : p)),
      resolvedMeta,
    );
  }

  function removeProvider(pIdx: number) {
    if (providers.length <= 1) return;
    const removed = providers[pIdx];
    setEditingModel(null);
    updateDiscoveredModels((curr) => omitRecordKey(curr, removed.id));
    setProbeResults((curr) => omitRecordKey(curr, removed.id));
    setProbingMode((curr) => omitRecordKey(curr, removed.id));
    onChangeProviders(
      providers.filter((_, idx) => idx !== pIdx),
      { kind: 'remove-provider', providerId: removed.id },
    );
  }

  function addModel(pIdx: number) {
    const p = providers[pIdx];
    const previousModel = p.models[p.models.length - 1];
    const inheritedEfforts =
      previousModel && previousModel.reasoning_efforts.length > 0
        ? [...previousModel.reasoning_efforts]
        : ['none'];
    const existingIds = new Set(p.models.map((m) => m.id));
    let seq = p.models.length + 1;
    while (existingIds.has(`custom-model-${seq}`)) {
      seq += 1;
    }
    const nextModel: ProviderModelSpec = {
      id: `custom-model-${seq}`,
      context_window: 272_000,
      max_output_tokens: 32_000,
      reasoning_efforts: inheritedEfforts,
      off_peak_pricing: false,
    };
    updateProvider(pIdx, { models: [...p.models, nextModel] });
    setEditingModel({ pIdx, mIdx: p.models.length });
  }

  function updateModel(pIdx: number, mIdx: number, patch: Partial<ProviderModelSpec>) {
    const p = providers[pIdx];
    let meta: ProviderChangeMeta | undefined;
    if (patch.id !== undefined) {
      const providerId = p.id.trim();
      const fromModelId = p.models[mIdx].id.trim();
      const toModelId = patch.id.trim();
      if (
        providerId &&
        fromModelId &&
        toModelId &&
        fromModelId !== toModelId &&
        !p.models.some((m, idx) => idx !== mIdx && m.id.trim() === toModelId)
      ) {
        meta = { kind: 'rename-model', providerId, fromModelId, toModelId };
      }
    }
    const nextModels = p.models.map((m, idx) => (idx === mIdx ? { ...m, ...patch } : m));
    updateProvider(pIdx, { models: nextModels }, meta);
  }

  function removeModel(pIdx: number, mIdx: number) {
    const p = providers[pIdx];
    if (p.models.length <= 1) return;
    const removedModel = p.models[mIdx];
    updateProvider(
      pIdx,
      { models: p.models.filter((_, idx) => idx !== mIdx) },
      { kind: 'remove-model', providerId: p.id, modelId: removedModel.id },
    );
    if (editingModel?.pIdx === pIdx) {
      if (editingModel.mIdx === mIdx) {
        setEditingModel(null);
      } else if (editingModel.mIdx > mIdx) {
        setEditingModel({ pIdx, mIdx: editingModel.mIdx - 1 });
      }
    }
  }

  async function handleProbe(pIdx: number, mode: 'read' | 'test') {
    const p = providers[pIdx];
    if (!p || probingMode[p.id]) return;
    const pid = p.id;
    const normalizedBaseUrl = normalizeProviderBaseUrl(p.base_url);
    const apiType = p.api_type;
    setProbingMode((prev) => ({ ...prev, [pid]: mode }));
    try {
      const res = await api.probeProvider({
        provider_id: p.id,
        base_url: p.base_url,
        api_type: p.api_type,
        api_key: p.api_key || undefined,
      });
      if (res.ok) {
        const foundModels = res.models ?? [];
        if (mode === 'read' || foundModels.length > 0) {
          updateDiscoveredModels((prev) => ({
            ...prev,
            [pid]: {
              baseUrl: normalizedBaseUrl,
              apiType,
              models: foundModels,
            },
          }));
        }
        if (mode === 'read') {
          setProbeResults((prev) => ({
            ...prev,
            [pid]: {
              ok: true,
              text:
                foundModels.length > 0
                  ? t('settings.probeRead', { found: foundModels.length, ms: res.latency_ms })
                  : t('settings.probeReadEmpty', { ms: res.latency_ms }),
            },
          }));
        } else {
          setProbeResults((prev) => ({
            ...prev,
            [pid]: {
              ok: true,
              text: t('settings.probeOk', { status: res.status, ms: res.latency_ms }),
            },
          }));
        }
      } else {
        const detail = (res.detail || '').trim();
        setProbeResults((prev) => ({
          ...prev,
          [pid]: {
            ok: false,
            text: detail ? `${t('settings.probeFailed')} · ${detail}` : t('settings.probeFailed'),
          },
        }));
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setProbeResults((prev) => ({ ...prev, [pid]: { ok: false, text: msg } }));
      onNotify('error', msg);
    } finally {
      setProbingMode((prev) => omitRecordKey(prev, pid));
    }
  }

  return (
    <div className="flex flex-col gap-4">
      {providers.map((provider, pIdx) => {
        const isOpen = Boolean(expanded[provider.id] ?? pIdx === 0);
        const probe = probeResults[provider.id];
        const activeProbeMode = probingMode[provider.id];
        const isProbing = Boolean(activeProbeMode);
        const discovered = getCachedDiscoveredModels(discoveredModels, provider);
        return (
          <div
            key={`${provider.id}-${pIdx}`}
            className="rounded-[6px] border border-rule bg-bench overflow-hidden"
          >
            <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3">
              <button
                type="button"
                aria-expanded={isOpen}
                onClick={() =>
                  setExpanded((prev) => ({ ...prev, [provider.id]: !isOpen }))
                }
                className="flex items-center gap-2.5 text-left min-w-0"
              >
                <span className="inline-flex h-5 w-5 items-center justify-center rounded-[3px] border border-rule bg-canvas text-ink-secondary">
                  <ChevronRight
                    data-open={isOpen ? 'true' : 'false'}
                    className="foundry-chevron h-3.5 w-3.5"
                  />
                </span>
                <span className="text-[14px] font-semibold text-ink-primary truncate">
                  {provider.name || provider.id}
                </span>
                <span className="rounded-[3px] border border-rule bg-canvas px-1.5 py-0.5 font-mono text-[11px] text-ink-muted">
                  {provider.id}
                </span>
                <StatusPill tone={provider.api_key_configured || provider.api_key ? 'patina' : 'neutral'}>
                  {provider.api_key_configured || provider.api_key
                    ? t('settings.providerKeySaved')
                    : t('settings.providerKeyEmpty')}
                </StatusPill>
              </button>

              <div className="flex items-center gap-2.5">
                <span className="font-mono text-[11.5px] text-ink-muted">
                  {t('settings.providerModelCount', { count: provider.models.length })}
                </span>
                <ConfirmRemoveButton
                  label={t('settings.removeProvider')}
                  confirmLabel={t('settings.removeProviderConfirm')}
                  idleHint={t('settings.removeProviderClickHint')}
                  confirmHint={t('settings.removeProviderConfirmHint')}
                  disabled={providers.length <= 1}
                  onConfirm={() => removeProvider(pIdx)}
                />
              </div>
            </div>

            <ProviderCardBody stateKey={isOpen ? 'open' : 'closed'}>
              {!isOpen ? (
                <div className="border-t border-rule/70 px-4 py-2.5 flex flex-wrap gap-2">
                  {provider.models.map((m) => (
                    <div
                      key={m.id}
                      className="flex items-center justify-between gap-4 rounded-[4px] border border-rule bg-canvas px-3 py-1.5 text-[12px] min-w-[240px]"
                    >
                      <span className="font-mono font-medium text-ink-primary">{m.id}</span>
                      <span className="inline-flex items-center gap-1.5">
                        {m.off_peak_pricing && (
                          <span className="rounded-[3px] border border-brass-rule bg-brass-tint px-1.5 py-0 font-mono text-[10px] text-brass">
                            {t('settings.offPeakTag')}
                          </span>
                        )}
                        <span className="font-mono text-[11px] text-ink-muted">
                          {(m.context_window / 1000).toFixed(1)}k ctx
                        </span>
                      </span>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="border-t border-rule px-4 py-4 flex flex-col gap-4">
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                    <div className="flex flex-col gap-1">
                      <label className="text-[11.5px] text-ink-muted">{t('settings.providerName')}</label>
                      <Input
                        value={provider.name}
                        onChange={(e) => updateProvider(pIdx, { name: e.target.value })}
                      />
                    </div>
                    <div className="flex flex-col gap-1">
                      <label className="text-[11.5px] text-ink-muted">{t('settings.providerId')}</label>
                      <Input
                        value={provider.id}
                        onChange={(e) => updateProvider(pIdx, { id: e.target.value.toLowerCase() })}
                        className="font-mono"
                      />
                    </div>
                  </div>

                  <div className="grid grid-cols-1 md:grid-cols-[180px_minmax(0,1fr)_minmax(0,1fr)] gap-3">
                    <div className="flex flex-col gap-1">
                      <label className="text-[11.5px] text-ink-muted">{t('settings.apiType')}</label>
                      <Select
                        value={provider.api_type}
                        onChange={(e) =>
                          updateProvider(pIdx, {
                            api_type: e.target.value as ProviderSpec['api_type'],
                          })
                        }
                      >
                        <option value="openai">OpenAI Responses</option>
                        <option value="openai-compatible">OpenAI Compatible</option>
                        <option value="anthropic">Anthropic</option>
                      </Select>
                    </div>
                    <div className="flex flex-col gap-1">
                      <label className="text-[11.5px] text-ink-muted">{t('settings.apiUrl')}</label>
                      <Input
                        value={provider.base_url}
                        onChange={(e) => updateProvider(pIdx, { base_url: e.target.value })}
                        className="font-mono"
                      />
                    </div>
                    <div className="flex flex-col gap-1">
                      <label className="text-[11.5px] text-ink-muted">{t('settings.apiKey')}</label>
                      <Input
                        type="password"
                        value={provider.api_key ?? ''}
                        onChange={(e) => updateProvider(pIdx, { api_key: e.target.value })}
                        placeholder={
                          provider.api_key_configured
                            ? t('settings.apiKeyPlaceholderSaved')
                            : t('settings.apiKeyPlaceholderNew')
                        }
                        className="font-mono"
                      />
                    </div>
                  </div>

                  {/* Models table */}
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-[12px] border-collapse">
                      <thead>
                        <tr className="border-b border-rule text-[11px] text-ink-muted">
                          <th className="py-2 pr-3 font-medium">{t('settings.modelId')}</th>
                          <th className="py-2 pr-3 font-medium">{t('settings.contextWindow')}</th>
                          <th className="py-2 pr-3 font-medium">{t('settings.maxOutput')}</th>
                          <th className="py-2 pr-3 font-medium">{t('settings.reasoningEfforts')}</th>
                          <th className="py-2 pr-3 font-medium whitespace-nowrap">
                            {t('settings.offPeakColumn')}
                          </th>
                          <th className="py-2 text-right font-medium">{t('settings.actions')}</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-rule/60">
                        {provider.models.map((m, mIdx) => {
                          const isEdit = editingModel?.pIdx === pIdx && editingModel?.mIdx === mIdx;
                          if (isEdit) {
                            return (
                              <tr key={mIdx}>
                                <td className="py-2 pr-2 align-middle">
                                  <ModelIdCombobox
                                    value={m.id}
                                    onChange={(nextId) => updateModel(pIdx, mIdx, { id: nextId })}
                                    discoveredModels={discovered}
                                    existingModelIds={provider.models.map((item) => item.id)}
                                    isReading={activeProbeMode === 'read'}
                                    readError={probe && !probe.ok ? probe.text : null}
                                    onReadModels={() => handleProbe(pIdx, 'read')}
                                  />
                                </td>
                                <td className="py-2 pr-2 align-middle">
                                  <ContextWindowCombobox
                                    value={m.context_window}
                                    onChange={(nextCtx) =>
                                      updateModel(pIdx, mIdx, { context_window: nextCtx })
                                    }
                                    onSelectPreset={(preset) =>
                                      updateModel(pIdx, mIdx, {
                                        context_window: preset.value,
                                        max_output_tokens: preset.maxOutput,
                                      })
                                    }
                                  />
                                </td>
                                <td className="py-2 pr-2 align-middle">
                                  <Input
                                    type="number"
                                    min={1}
                                    value={m.max_output_tokens}
                                    aria-label={t('settings.maxOutput')}
                                    onChange={(e) =>
                                      updateModel(pIdx, mIdx, {
                                        max_output_tokens: Math.max(1, Number(e.target.value) || 1),
                                      })
                                    }
                                    className="h-7 font-mono text-[11.5px] tabular-nums w-24"
                                  />
                                </td>
                                <td className="py-2 pr-2 align-middle">
                                  <ReasoningEffortsEditor
                                    value={m.reasoning_efforts}
                                    onChange={(nextEfforts) =>
                                      updateModel(pIdx, mIdx, { reasoning_efforts: nextEfforts })
                                    }
                                  />
                                </td>
                                <td className="py-2 pr-3 align-middle whitespace-nowrap">
                                  <div className="inline-flex items-center gap-2">
                                    <Switch
                                      checked={Boolean(m.off_peak_pricing)}
                                      onCheckedChange={(checked) =>
                                        updateModel(pIdx, mIdx, { off_peak_pricing: checked })
                                      }
                                      aria-label={t('settings.offPeakToggleAria', { model: m.id })}
                                    />
                                    <span
                                      className={cn(
                                        'text-[11px]',
                                        m.off_peak_pricing ? 'font-medium text-brass' : 'text-ink-muted',
                                      )}
                                    >
                                      {m.off_peak_pricing
                                        ? t('settings.offPeakEnabled')
                                        : t('settings.offPeakDisabled')}
                                    </span>
                                  </div>
                                </td>
                                <td className="py-2 text-right align-middle whitespace-nowrap">
                                  <Button size="sm" variant="primary" onClick={() => setEditingModel(null)}>
                                    {t('app.done')}
                                  </Button>
                                </td>
                              </tr>
                            );
                          }
                          return (
                            <tr key={`${m.id}-${mIdx}`}>
                              <td className="py-2.5 pr-3 font-mono font-semibold text-ink-primary">{m.id}</td>
                              <td className="py-2.5 pr-3 font-mono text-ink-secondary tabular-nums">
                                {formatInteger(m.context_window)}
                              </td>
                              <td className="py-2.5 pr-3 font-mono text-ink-secondary tabular-nums">
                                {formatInteger(m.max_output_tokens)}
                              </td>
                              <td className="py-2.5 pr-3 font-mono text-ink-secondary">
                                {m.reasoning_efforts.join(', ') || 'none'}
                              </td>
                              <td className="py-2.5 pr-3 align-middle whitespace-nowrap">
                                <div className="inline-flex items-center gap-2">
                                  <Switch
                                    checked={Boolean(m.off_peak_pricing)}
                                    onCheckedChange={(checked) =>
                                      updateModel(pIdx, mIdx, { off_peak_pricing: checked })
                                    }
                                    aria-label={t('settings.offPeakToggleAria', { model: m.id })}
                                  />
                                  <span
                                    className={cn(
                                      'text-[11px]',
                                      m.off_peak_pricing ? 'font-medium text-brass' : 'text-ink-muted',
                                    )}
                                  >
                                    {m.off_peak_pricing
                                      ? t('settings.offPeakEnabled')
                                      : t('settings.offPeakDisabled')}
                                  </span>
                                </div>
                              </td>
                              <td className="py-2.5 text-right whitespace-nowrap">
                                <div className="inline-flex items-center gap-1.5">
                                  <Button size="sm" onClick={() => setEditingModel({ pIdx, mIdx })}>
                                    {t('app.edit')}
                                  </Button>
                                  <Button
                                    size="sm"
                                    disabled={provider.models.length <= 1}
                                    onClick={() => removeModel(pIdx, mIdx)}
                                  >
                                    {t('app.remove')}
                                  </Button>
                                </div>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>

                  {/* Action bar */}
                  <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Button size="sm" onClick={() => addModel(pIdx)}>
                        <Plus className="h-3.5 w-3.5" />
                        {t('settings.addModel')}
                      </Button>
                      <Button
                        size="sm"
                        disabled={isProbing}
                        onClick={() => void handleProbe(pIdx, 'read')}
                      >
                        <span>
                          {activeProbeMode === 'read'
                            ? t('settings.readingModels')
                            : t('settings.fetchModels')}
                        </span>
                        {discovered.length > 0 && activeProbeMode !== 'read' && (
                          <span className="rounded-[3px] bg-patina-tint px-1.5 py-0.5 font-mono text-[10.5px] leading-none text-patina tabular-nums">
                            {discovered.length}
                          </span>
                        )}
                      </Button>
                      <Button
                        size="sm"
                        disabled={isProbing}
                        onClick={() => void handleProbe(pIdx, 'test')}
                      >
                        {activeProbeMode === 'test' ? t('settings.testing') : t('settings.testConnection')}
                      </Button>
                    </div>
                    {probe?.ok && (
                      <span className="min-w-0 max-w-full font-mono text-[11.5px] text-patina break-words">
                        {probe.text}
                      </span>
                    )}
                  </div>
                  {probe && !probe.ok && (
                    <div
                      role="alert"
                      className="rounded-[5px] border border-oxide-rule bg-oxide-tint px-3 py-2 font-mono text-[11.5px] leading-relaxed text-oxide-text whitespace-pre-wrap break-words [overflow-wrap:anywhere] select-text"
                    >
                      {probe.text}
                    </div>
                  )}
                </div>
              )}
            </ProviderCardBody>
          </div>
        );
      })}
    </div>
  );
}
