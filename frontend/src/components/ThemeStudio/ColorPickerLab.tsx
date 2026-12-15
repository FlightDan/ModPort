import { Check, Copy, Pipette, RotateCcw } from 'lucide-react';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  clamp,
  getHarmonySwatches,
  hexToRgb,
  hslToRgb,
  hsvToRgb,
  normalizeHex,
  rgbToHex,
  rgbToHsl,
  rgbToHsv,
} from '../../lib/colorMath';
import { cn } from '../ui/Primitives';

interface EyeDropperResult {
  sRGBHex: string;
}

interface EyeDropperApi {
  open: () => Promise<EyeDropperResult>;
}

declare global {
  interface Window {
    EyeDropper?: new () => EyeDropperApi;
  }
}

function ChannelSliderRow({
  code,
  label,
  value,
  min,
  max,
  unit,
  trackGradient,
  ariaLabel,
  onChange,
}: {
  code: string;
  label: string;
  value: number;
  min: number;
  max: number;
  unit?: string;
  trackGradient: string;
  ariaLabel: string;
  onChange: (next: number) => void;
}) {
  const rounded = Math.round(value);

  return (
    <div className="grid grid-cols-[50px_1fr_54px] items-center gap-1.5">
      <div className="flex items-center gap-1 min-w-0">
        <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-[3px] border border-rule bg-rail font-mono text-[10px] font-semibold text-ink-primary">
          {code}
        </span>
        <span className="truncate text-[11px] text-ink-secondary">{label}</span>
      </div>

      <input
        type="range"
        min={min}
        max={max}
        step={1}
        value={rounded}
        aria-label={ariaLabel}
        onChange={(ev) => onChange(Number(ev.target.value))}
        className="foundry-color-slider"
        style={{ background: trackGradient }}
      />

      <div className="relative flex items-center">
        <input
          type="number"
          min={min}
          max={max}
          value={rounded}
          aria-label={`${ariaLabel} value`}
          onChange={(ev) => {
            const parsed = Number(ev.target.value);
            if (!Number.isNaN(parsed)) {
              onChange(clamp(Math.round(parsed), min, max));
            }
          }}
          className={cn(
            'h-[22px] w-full rounded-[4px] border border-rule bg-canvas px-1.5 text-right font-mono text-[10.5px] text-ink-primary tabular-nums [appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none focus:border-patina focus:outline-none',
            unit && 'pr-4',
          )}
        />
        {unit && (
          <span className="pointer-events-none absolute right-1.5 font-mono text-[9.5px] text-ink-muted">
            {unit}
          </span>
        )}
      </div>
    </div>
  );
}

export function ColorPickerLab({
  slotKey,
  slotLabel,
  hex,
  onChangeHex,
}: {
  slotKey: string;
  slotLabel: string;
  hex: string;
  onChangeHex: (nextHex: string, coalesceMs?: number) => void;
}) {
  const { t } = useTranslation();
  const normalizedHex = normalizeHex(hex) ?? '#4ba391';
  const rgb = useMemo(() => hexToRgb(normalizedHex), [normalizedHex]);
  const hsv = useMemo(() => rgbToHsv(rgb), [rgb]);
  const hsl = useMemo(() => rgbToHsl(rgb), [rgb]);

  // Preserve hue across neutral/black/white endpoints so SV canvas & HSL sliders don't snap to red.
  const [preservedHue, setPreservedHue] = useState<number>(() => hsv.h);
  const [baselineHex, setBaselineHex] = useState<string>(normalizedHex);
  const [hexDraft, setHexDraft] = useState<string>(normalizedHex);
  const [hexInvalid, setHexInvalid] = useState(false);
  const [copied, setCopied] = useState(false);

  const svCanvasRef = useRef<HTMLDivElement | null>(null);
  const hueBarRef = useRef<HTMLDivElement | null>(null);
  const prevSlotKeyRef = useRef<string>(slotKey);

  // Sync baseline color whenever user switches to another color slot
  useEffect(() => {
    if (prevSlotKeyRef.current !== slotKey) {
      prevSlotKeyRef.current = slotKey;
      setBaselineHex(normalizedHex);
      setHexDraft(normalizedHex);
      setHexInvalid(false);
      if (hsv.s > 1) {
        setPreservedHue(hsv.h);
      }
    }
  }, [hsv.h, hsv.s, normalizedHex, slotKey]);

  // Keep draft synchronized with external hex changes (presets, undo, slider drags)
  useEffect(() => {
    setHexDraft(normalizedHex);
    setHexInvalid(false);
    if (hsv.s > 1 && hsv.v > 1) {
      setPreservedHue(hsv.h);
    }
  }, [hsv.h, hsv.s, hsv.v, normalizedHex]);

  const activeHue = hsv.s > 1 && hsv.v > 1 ? hsv.h : preservedHue;
  const supportsEyeDropper = typeof window !== 'undefined' && typeof window.EyeDropper === 'function';

  const harmonies = useMemo(() => getHarmonySwatches(normalizedHex), [normalizedHex]);

  function updateFromSvPointer(clientX: number, clientY: number) {
    const el = svCanvasRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    const nextS = clamp(((clientX - rect.left) / rect.width) * 100, 0, 100);
    const nextV = clamp((1 - (clientY - rect.top) / rect.height) * 100, 0, 100);
    const nextHex = rgbToHex(hsvToRgb({ h: activeHue, s: nextS, v: nextV }));
    onChangeHex(nextHex, 450);
  }

  function updateFromHuePointer(clientX: number) {
    const el = hueBarRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return;
    const nextH = clamp(((clientX - rect.left) / rect.width) * 360, 0, 359.9);
    setPreservedHue(nextH);
    const nextHex = rgbToHex(hsvToRgb({ h: nextH, s: hsv.s, v: hsv.v }));
    onChangeHex(nextHex, 450);
  }

  function handleSvPointerDown(ev: React.PointerEvent<HTMLDivElement>) {
    ev.preventDefault();
    ev.currentTarget.setPointerCapture(ev.pointerId);
    updateFromSvPointer(ev.clientX, ev.clientY);
  }

  function handleSvPointerMove(ev: React.PointerEvent<HTMLDivElement>) {
    if (!ev.currentTarget.hasPointerCapture(ev.pointerId)) return;
    updateFromSvPointer(ev.clientX, ev.clientY);
  }

  function handleSvKeyDown(ev: React.KeyboardEvent<HTMLDivElement>) {
    const step = ev.shiftKey ? 10 : 2;
    let nextS = hsv.s;
    let nextV = hsv.v;
    if (ev.key === 'ArrowRight') nextS = clamp(hsv.s + step, 0, 100);
    else if (ev.key === 'ArrowLeft') nextS = clamp(hsv.s - step, 0, 100);
    else if (ev.key === 'ArrowUp') nextV = clamp(hsv.v + step, 0, 100);
    else if (ev.key === 'ArrowDown') nextV = clamp(hsv.v - step, 0, 100);
    else return;
    ev.preventDefault();
    onChangeHex(rgbToHex(hsvToRgb({ h: activeHue, s: nextS, v: nextV })), 250);
  }

  function handleHuePointerDown(ev: React.PointerEvent<HTMLDivElement>) {
    ev.preventDefault();
    ev.currentTarget.setPointerCapture(ev.pointerId);
    updateFromHuePointer(ev.clientX);
  }

  function handleHuePointerMove(ev: React.PointerEvent<HTMLDivElement>) {
    if (!ev.currentTarget.hasPointerCapture(ev.pointerId)) return;
    updateFromHuePointer(ev.clientX);
  }

  function handleRgbChannel(channel: 'r' | 'g' | 'b', nextVal: number) {
    const nextRgb = { ...rgb, [channel]: clamp(Math.round(nextVal), 0, 255) };
    const nextHsv = rgbToHsv(nextRgb);
    if (nextHsv.s > 1) {
      setPreservedHue(nextHsv.h);
    }
    onChangeHex(rgbToHex(nextRgb), 450);
  }

  function handleHslChannel(channel: 'h' | 's' | 'l', nextVal: number) {
    const nextH = channel === 'h' ? clamp(nextVal, 0, 360) : activeHue;
    const nextS = channel === 's' ? clamp(nextVal, 0, 100) : hsl.s;
    const nextL = channel === 'l' ? clamp(nextVal, 0, 100) : hsl.l;
    if (channel === 'h') {
      setPreservedHue(nextH);
    }
    onChangeHex(rgbToHex(hslToRgb({ h: nextH, s: nextS, l: nextL })), 450);
  }

  function handleHexInputChange(raw: string) {
    setHexDraft(raw);
    const cleaned = raw.trim().replace(/^#/, '');
    if (/^[0-9a-fA-F]{6}$/.test(cleaned)) {
      const valid = `#${cleaned.toLowerCase()}`;
      setHexInvalid(false);
      onChangeHex(valid, 0);
    } else if (/^[0-9a-fA-F]{0,6}$/.test(cleaned)) {
      setHexInvalid(false);
    } else {
      setHexInvalid(true);
    }
  }

  function commitHexInput() {
    const parsed = normalizeHex(hexDraft);
    if (parsed) {
      setHexDraft(parsed);
      setHexInvalid(false);
      onChangeHex(parsed, 0);
    } else {
      setHexDraft(normalizedHex);
      setHexInvalid(false);
    }
  }

  async function handleCopyHex() {
    try {
      await navigator.clipboard.writeText(normalizedHex);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1400);
    } catch {
      // Clipboard unavailable in restricted context
    }
  }

  async function handleEyeDropper() {
    if (!window.EyeDropper) return;
    try {
      const dropper = new window.EyeDropper();
      const res = await dropper.open();
      const parsed = normalizeHex(res.sRGBHex);
      if (parsed) {
        onChangeHex(parsed, 0);
      }
    } catch {
      // User cancelled eyedropper
    }
  }

  const rGradient = `linear-gradient(to right, rgb(0, ${rgb.g}, ${rgb.b}), rgb(255, ${rgb.g}, ${rgb.b}))`;
  const gGradient = `linear-gradient(to right, rgb(${rgb.r}, 0, ${rgb.b}), rgb(${rgb.r}, 255, ${rgb.b}))`;
  const bGradient = `linear-gradient(to right, rgb(${rgb.r}, ${rgb.g}, 0), rgb(${rgb.r}, ${rgb.g}, 255))`;
  const hGradient =
    'linear-gradient(to right, #ff3b30 0%, #ffcc00 17%, #34c759 33%, #00c7be 50%, #007aff 67%, #af52de 83%, #ff3b30 100%)';
  const sGradient = `linear-gradient(to right, hsl(${Math.round(activeHue)}, 0%, ${Math.round(hsl.l)}%), hsl(${Math.round(activeHue)}, 100%, ${Math.round(hsl.l)}%))`;
  const lGradient = `linear-gradient(to right, #000000 0%, hsl(${Math.round(activeHue)}, ${Math.round(hsl.s)}%, 50%) 50%, #ffffff 100%)`;

  const changedFromBaseline = baselineHex !== normalizedHex;

  return (
    <div className="flex flex-col gap-2 rounded-[6px] border border-rule bg-bench p-2.5">
      {/* Active Slot Header */}
      <div className="flex items-center justify-between gap-2">
        <span className="text-[11.5px] font-semibold text-ink-primary truncate">{slotLabel}</span>
        {changedFromBaseline && (
          <button
            type="button"
            onClick={() => onChangeHex(baselineHex, 0)}
            className="foundry-btn inline-flex items-center gap-1 rounded-[4px] px-1.5 py-0.5 text-[10.5px] text-ink-secondary hover:bg-hover hover:text-ink-primary"
            title={t('themeStudio.revertColor')}
          >
            <RotateCcw className="h-3 w-3" />
            <span>{t('themeStudio.revertColor')}</span>
          </button>
        )}
      </div>

      {/* 2D Saturation-Value Palette Canvas */}
      <div
        ref={svCanvasRef}
        role="slider"
        tabIndex={0}
        aria-label={t('themeStudio.paletteCanvasAria', { slot: slotLabel })}
        aria-valuetext={`${normalizedHex} (S ${Math.round(hsv.s)}%, V ${Math.round(hsv.v)}%)`}
        onPointerDown={handleSvPointerDown}
        onPointerMove={handleSvPointerMove}
        onKeyDown={handleSvKeyDown}
        className="relative h-[112px] w-full cursor-crosshair overflow-hidden rounded-[5px] border border-rule-strong select-none touch-none focus-visible:outline-2 focus-visible:outline-patina"
        style={{
          backgroundColor: `hsl(${activeHue}, 100%, 50%)`,
          backgroundImage:
            'linear-gradient(to top, #000000, rgba(0,0,0,0)), linear-gradient(to right, #ffffff, rgba(255,255,255,0))',
        }}
      >
        <span
          aria-hidden="true"
          className="pointer-events-none absolute h-4 w-4 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white shadow-[0_0_0_1.5px_rgba(0,0,0,0.75),0_2px_4px_rgba(0,0,0,0.5)]"
          style={{
            left: `${clamp(hsv.s, 0, 100)}%`,
            top: `${clamp(100 - hsv.v, 0, 100)}%`,
            backgroundColor: normalizedHex,
          }}
        />
      </div>

      {/* Hue Rainbow Spectrum Bar */}
      <div
        ref={hueBarRef}
        role="slider"
        tabIndex={0}
        aria-label={t('themeStudio.hueBarAria')}
        aria-valuemin={0}
        aria-valuemax={360}
        aria-valuenow={Math.round(activeHue)}
        onPointerDown={handleHuePointerDown}
        onPointerMove={handleHuePointerMove}
        onKeyDown={(ev) => {
          const step = ev.shiftKey ? 15 : 3;
          if (ev.key === 'ArrowRight' || ev.key === 'ArrowUp') {
            ev.preventDefault();
            handleHslChannel('h', (activeHue + step) % 360);
          } else if (ev.key === 'ArrowLeft' || ev.key === 'ArrowDown') {
            ev.preventDefault();
            handleHslChannel('h', (activeHue - step + 360) % 360);
          }
        }}
        className="relative h-3.5 w-full cursor-ew-resize rounded-full border border-rule-strong select-none touch-none"
        style={{ background: hGradient }}
      >
        <span
          aria-hidden="true"
          className="pointer-events-none absolute top-1/2 h-4 w-4 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white shadow-[0_0_0_1.5px_rgba(0,0,0,0.75)]"
          style={{
            left: `${clamp((activeHue / 360) * 100, 0, 100)}%`,
            backgroundColor: `hsl(${activeHue}, 100%, 50%)`,
          }}
        />
      </div>

      {/* Split Before/After Swatch + #HEX Input + Copy + Eyedropper */}
      <div className="flex items-center gap-2">
        <div
          className="flex h-8 w-12 shrink-0 overflow-hidden rounded-[4px] border border-rule-strong"
          title={t('themeStudio.beforeAfterHint')}
        >
          <button
            type="button"
            onClick={() => onChangeHex(baselineHex, 0)}
            aria-label={t('themeStudio.revertColor')}
            className="h-full w-1/2 cursor-pointer border-r border-black/25"
            style={{ backgroundColor: baselineHex }}
          />
          <span
            className="block h-full w-1/2"
            style={{ backgroundColor: normalizedHex }}
          />
        </div>

        <div className="relative flex-1 min-w-0">
          <input
            type="text"
            value={hexDraft}
            spellCheck={false}
            autoComplete="off"
            aria-label={t('themeStudio.hexInputAria')}
            placeholder="#4ba391"
            onChange={(ev) => handleHexInputChange(ev.target.value)}
            onBlur={commitHexInput}
            onKeyDown={(ev) => {
              if (ev.key === 'Enter') {
                commitHexInput();
                ev.currentTarget.blur();
              } else if (ev.key === 'Escape') {
                setHexDraft(normalizedHex);
                setHexInvalid(false);
                ev.currentTarget.blur();
              }
            }}
            className={cn(
              'h-8 w-full rounded-[4px] border bg-canvas px-2.5 font-mono text-[12.5px] uppercase tracking-[0.02em] text-ink-primary focus:outline-none',
              hexInvalid
                ? 'border-oxide focus:border-oxide'
                : 'border-rule focus:border-patina',
            )}
          />
        </div>

        <button
          type="button"
          onClick={() => void handleCopyHex()}
          title={t('app.copy')}
          aria-label={t('app.copy')}
          className="foundry-btn inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-[4px] border border-rule bg-canvas text-ink-secondary hover:border-rule-strong hover:bg-hover hover:text-ink-primary"
        >
          {copied ? <Check className="h-3.5 w-3.5 text-patina" /> : <Copy className="h-3.5 w-3.5" />}
        </button>

        {supportsEyeDropper && (
          <button
            type="button"
            onClick={() => void handleEyeDropper()}
            title={t('themeStudio.eyedropper')}
            aria-label={t('themeStudio.eyedropper')}
            className="foundry-btn inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-[4px] border border-rule bg-canvas text-ink-secondary hover:border-rule-strong hover:bg-hover hover:text-ink-primary"
          >
            <Pipette className="h-3.5 w-3.5" />
          </button>
        )}
      </div>

      {/* Three-Primary RGB Continuous Sliders */}
      <div className="flex flex-col gap-1.5 border-t border-rule pt-2">
        <div className="flex items-center justify-between text-[10.5px] font-medium text-ink-muted">
          <span>{t('themeStudio.rgbSection')}</span>
          <span className="font-mono text-[10px] tabular-nums">
            rgb({rgb.r}, {rgb.g}, {rgb.b})
          </span>
        </div>

        <ChannelSliderRow
          code="R"
          label={t('themeStudio.channelR')}
          value={rgb.r}
          min={0}
          max={255}
          trackGradient={rGradient}
          ariaLabel={t('themeStudio.channelR')}
          onChange={(v) => handleRgbChannel('r', v)}
        />
        <ChannelSliderRow
          code="G"
          label={t('themeStudio.channelG')}
          value={rgb.g}
          min={0}
          max={255}
          trackGradient={gGradient}
          ariaLabel={t('themeStudio.channelG')}
          onChange={(v) => handleRgbChannel('g', v)}
        />
        <ChannelSliderRow
          code="B"
          label={t('themeStudio.channelB')}
          value={rgb.b}
          min={0}
          max={255}
          trackGradient={bGradient}
          ariaLabel={t('themeStudio.channelB')}
          onChange={(v) => handleRgbChannel('b', v)}
        />
      </div>

      {/* HSL Tone Continuous Sliders (Hue / Saturation / Lightness) */}
      <div className="flex flex-col gap-1.5 border-t border-rule pt-2">
        <div className="flex items-center justify-between text-[10.5px] font-medium text-ink-muted">
          <span>{t('themeStudio.hslSection')}</span>
          <span className="font-mono text-[10px] tabular-nums">
            hsl({Math.round(activeHue)}°, {Math.round(hsl.s)}%, {Math.round(hsl.l)}%)
          </span>
        </div>

        <ChannelSliderRow
          code="H"
          label={t('themeStudio.channelH')}
          value={activeHue}
          min={0}
          max={360}
          unit="°"
          trackGradient={hGradient}
          ariaLabel={t('themeStudio.channelH')}
          onChange={(v) => handleHslChannel('h', v)}
        />
        <ChannelSliderRow
          code="S"
          label={t('themeStudio.channelS')}
          value={hsl.s}
          min={0}
          max={100}
          unit="%"
          trackGradient={sGradient}
          ariaLabel={t('themeStudio.channelS')}
          onChange={(v) => handleHslChannel('s', v)}
        />
        <ChannelSliderRow
          code="L"
          label={t('themeStudio.channelL')}
          value={hsl.l}
          min={0}
          max={100}
          unit="%"
          trackGradient={lGradient}
          ariaLabel={t('themeStudio.channelL')}
          onChange={(v) => handleHslChannel('l', v)}
        />
      </div>

      {/* Quick Harmony Swatches */}
      <div className="flex flex-col gap-1.5 border-t border-rule pt-2.5">
        <span className="text-[11px] font-medium text-ink-muted">
          {t('themeStudio.harmonies')}
        </span>
        <div className="grid grid-cols-6 gap-1.5">
          {harmonies.map((sw) => (
            <button
              key={sw.id}
              type="button"
              onClick={() => onChangeHex(sw.hex, 0)}
              title={`${t(`themeStudio.harmony.${sw.id}`)} · ${sw.hex}`}
              aria-label={`${t(`themeStudio.harmony.${sw.id}`)} ${sw.hex}`}
              className="foundry-btn group flex flex-col items-center gap-1 rounded-[4px] border border-rule bg-canvas p-1 hover:border-rule-strong"
            >
              <span
                className="block h-4 w-full rounded-[2px] border border-black/20"
                style={{ backgroundColor: sw.hex }}
              />
              <span className="truncate max-w-full text-[9.5px] leading-none text-ink-muted group-hover:text-ink-primary">
                {t(`themeStudio.harmony.${sw.id}`)}
              </span>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
