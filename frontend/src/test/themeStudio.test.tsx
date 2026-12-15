import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ThemeStudioDrawer } from '../components/ThemeStudio/ThemeStudioDrawer';
import '../i18n';
import {
  contrastRatio,
  getHarmonySwatches,
  hexToRgb,
  hslToRgb,
  hsvToRgb,
  normalizeHex,
  rgbToHex,
  rgbToHsl,
  rgbToHsv,
  wcagGrade,
} from '../lib/colorMath';
import {
  BUILTIN_THEME_PRESETS,
  DEFAULT_PRECISION_FOUNDRY_TOKENS,
  ZERO_GRADE,
  applyThemeToDocument,
  deriveThemeTokens,
  formatThemeCss,
  formatThemeJson,
  loadThemeStore,
  parseImportedThemeJson,
} from '../lib/themeEngine';
import { useThemeStudio } from '../lib/useThemeStudio';

function StudioHarness({ onPreviewBanner = () => {} }: { onPreviewBanner?: () => void }) {
  const studio = useThemeStudio();
  return (
    <ThemeStudioDrawer
      open
      onClose={() => {}}
      allThemes={studio.allThemes}
      activeThemeId={studio.activeThemeId}
      workingRecipe={studio.workingRecipe}
      tokens={studio.tokens}
      colorScheme={studio.colorScheme}
      canUndo={studio.canUndo}
      onSelectTheme={studio.selectTheme}
      onUpdateSeed={studio.updateSeed}
      onUpdateGrade={studio.updateGrade}
      onResetGrade={studio.resetGrade}
      onBakeGrade={studio.bakeGrade}
      onSetTokenOverride={studio.setTokenOverride}
      onClearTokenOverride={studio.clearTokenOverride}
      onClearAllOverrides={studio.clearAllOverrides}
      onFlipLightDark={studio.flipLightDark}
      onResetToActivePreset={studio.resetToActivePreset}
      onSaveTheme={studio.saveTheme}
      onDeleteCustomTheme={studio.deleteCustomTheme}
      onImportRecipe={studio.importRecipe}
      onUndo={studio.undo}
      onPreviewBanner={onPreviewBanner}
    />
  );
}

describe('colorMath conversions and contrast', () => {
  it('normalizes 3-digit, 6-digit, and bare hex inputs and rejects malformed strings', () => {
    expect(normalizeHex('#4BA391')).toBe('#4ba391');
    expect(normalizeHex('  4ba391  ')).toBe('#4ba391');
    expect(normalizeHex('#3aF')).toBe('#33aaff');
    expect(normalizeHex('fff')).toBe('#ffffff');
    expect(normalizeHex('#12345')).toBeNull();
    expect(normalizeHex('not-a-color')).toBeNull();
  });

  it('roundtrips HEX <-> RGB <-> HSV <-> HSL faithfully', () => {
    for (const hex of ['#4ba391', '#c95c57', '#c2964f', '#161716', '#ecece8', '#3366ff']) {
      const rgb = hexToRgb(hex);
      expect(rgbToHex(rgb)).toBe(hex);
      expect(rgbToHex(hsvToRgb(rgbToHsv(rgb)))).toBe(hex);
      expect(rgbToHex(hslToRgb(rgbToHsl(rgb)))).toBe(hex);
    }
  });

  it('computes WCAG contrast ratios and generates 6 harmony swatches', () => {
    expect(contrastRatio('#ffffff', '#000000')).toBeCloseTo(21, 1);
    expect(wcagGrade(21)).toBe('AAA');
    expect(wcagGrade(5.0)).toBe('AA');
    expect(wcagGrade(3.2)).toBe('AA+');
    expect(wcagGrade(2.1)).toBe('Low');

    const swatches = getHarmonySwatches('#4ba391');
    expect(swatches).toHaveLength(6);
    for (const sw of swatches) {
      expect(normalizeHex(sw.hex)).toBe(sw.hex);
    }
  });
});

describe('themeEngine derivation, grading, and export/import', () => {
  it('preserves exact default Precision Foundry tokens with zero drift', () => {
    const derived = deriveThemeTokens(BUILTIN_THEME_PRESETS[0]);
    expect(derived.colorScheme).toBe('dark');
    expect(derived.tokens).toEqual(DEFAULT_PRECISION_FOUNDRY_TOKENS);
  });

  it('auto-adapts light presets to light colorScheme with readable ink and button contrast', () => {
    const frost = BUILTIN_THEME_PRESETS.find((p) => p.id === 'nordic-frost')!;
    const derived = deriveThemeTokens(frost);
    expect(derived.colorScheme).toBe('light');
    expect(contrastRatio(derived.tokens['--ink-primary'], derived.tokens['--bg-canvas'])).toBeGreaterThan(10);
    expect(contrastRatio(derived.tokens['--accent-patina-ink'], derived.tokens['--accent-patina'])).toBeGreaterThan(4.5);
  });

  it('applies RGB master grade shifts and roundtrips JSON & CSS export/import', () => {
    const base = BUILTIN_THEME_PRESETS[0];
    const warmer = {
      ...base,
      name: 'Warm Red Shift',
      grade: { ...ZERO_GRADE, r: 45, brightness: 6, saturation: 12 },
    };
    const baseRgb = hexToRgb(deriveThemeTokens(base).tokens['--accent-patina']);
    const warmRgb = hexToRgb(deriveThemeTokens(warmer).tokens['--accent-patina']);
    expect(warmRgb.r).toBeGreaterThan(baseRgb.r);

    const css = formatThemeCss(warmer);
    expect(css).toContain('--bg-canvas:');
    expect(css).toContain('--accent-patina:');

    const json = formatThemeJson(warmer);
    const parsed = parseImportedThemeJson(json);
    expect(parsed).not.toBeNull();
    expect(parsed!.name).toBe('Warm Red Shift');
    expect(parsed!.grade.r).toBe(45);

    const rawTokenImport = parseImportedThemeJson(
      JSON.stringify({ name: 'Raw Var Map', '--bg-canvas': '#10141c', '--accent-patina': '#38bdf8' }),
    );
    expect(rawTokenImport).not.toBeNull();
    expect(rawTokenImport!.seeds.canvas).toBe('#10141c');
    expect(rawTokenImport!.seeds.accent).toBe('#38bdf8');
    expect(parseImportedThemeJson('{invalid json')).toBeNull();
  });

  it('writes CSS variables onto documentElement', () => {
    const frost = BUILTIN_THEME_PRESETS.find((p) => p.id === 'nordic-frost')!;
    applyThemeToDocument(frost);
    expect(document.documentElement.style.getPropertyValue('--bg-canvas')).toBe('#f3f5f7');
    expect(document.documentElement.style.colorScheme).toBe('light');
    applyThemeToDocument(BUILTIN_THEME_PRESETS[0]);
  });
});

describe('ThemeStudioDrawer interactive workflows', () => {
  afterEach(() => {
    cleanup();
    window.localStorage.clear();
    applyThemeToDocument(BUILTIN_THEME_PRESETS[0]);
    vi.restoreAllMocks();
  });

  it('supports #hex input, RGB primary sliders, HSL sliders, global grading, and custom theme persistence', () => {
    const previewSpy = vi.fn();
    render(<StudioHarness onPreviewBanner={previewSpy} />);

    // Default active seed is accent (#4ba391)
    const hexInput = screen.getByLabelText('十六进制色号输入') as HTMLInputElement;
    expect(hexInput.value).toBe('#4ba391');

    // Enter a custom #hex code
    fireEvent.change(hexInput, { target: { value: '#ff6622' } });
    expect(document.documentElement.style.getPropertyValue('--accent-patina')).toBe('#ff6622');

    // Push Green slider smoothly via RGB primary slider
    const gSlider = screen.getByLabelText('绿') as HTMLInputElement;
    fireEvent.change(gSlider, { target: { value: '200' } });
    expect(document.documentElement.style.getPropertyValue('--accent-patina')).toBe('#ffc822');

    // Adjust Lightness (明亮) slider via HSL
    const lSlider = screen.getByLabelText('明亮') as HTMLInputElement;
    fireEvent.change(lSlider, { target: { value: '75' } });
    const afterBright = hexToRgb(document.documentElement.style.getPropertyValue('--accent-patina'));
    expect((afterBright.r + afterBright.g + afterBright.b) / 3).toBeGreaterThan(150);

    // Switch to Master Grade tab and nudge global Red tint
    fireEvent.click(screen.getByRole('tab', { name: '全局调相' }));
    const globalR = screen.getByLabelText('红相偏移') as HTMLInputElement;
    fireEvent.change(globalR, { target: { value: '40' } });
    expect(loadThemeStore().workingRecipe.grade.r).toBe(40);

    // Bake into seeds
    fireEvent.click(screen.getByRole('button', { name: '固化到核心色' }));
    expect(loadThemeStore().workingRecipe.grade.r).toBe(0);

    // Save as new custom theme and verify localStorage persistence
    const nameInput = screen.getByLabelText('输入新主题名称…') as HTMLInputElement;
    fireEvent.change(nameInput, { target: { value: 'Amber Test' } });
    fireEvent.click(screen.getByRole('button', { name: '存为新主题' }));
    const persisted = loadThemeStore();
    expect(persisted.customThemes.some((th) => th.name === 'Amber Test')).toBe(true);

    // Trigger banner preview
    fireEvent.click(screen.getByRole('button', { name: '预览横幅' }));
    expect(previewSpy).toHaveBeenCalledTimes(1);
  });
});
