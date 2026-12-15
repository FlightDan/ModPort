import {
  clamp,
  hexToRgb,
  hslToRgb,
  isLightColor,
  mixHex,
  normalizeHex,
  pickReadableInk,
  rgbToHex,
  rgbToHsl,
} from './colorMath';

export type SeedKey = 'canvas' | 'ink' | 'accent' | 'warning' | 'danger' | 'info';

export interface ThemeSeeds {
  canvas: string;
  ink: string;
  accent: string;
  warning: string;
  danger: string;
  info: string;
}

export interface ThemeGrade {
  /** Global Red channel tint shift (-60..+60) */
  r: number;
  /** Global Green channel tint shift (-60..+60) */
  g: number;
  /** Global Blue channel tint shift (-60..+60) */
  b: number;
  /** Global lightness shift (-30..+30) */
  brightness: number;
  /** Global saturation shift (-50..+50) */
  saturation: number;
  /** Surface hierarchy & border contrast shift (-30..+30) */
  contrast: number;
}

export interface ThemeTokens {
  '--bg-rail': string;
  '--bg-canvas': string;
  '--bg-bench': string;
  '--bg-elevated': string;
  '--bg-hover': string;
  '--border-rule': string;
  '--border-strong': string;

  '--ink-primary': string;
  '--ink-secondary': string;
  '--ink-muted': string;
  '--ink-done': string;
  '--ink-emphasis': string;

  '--accent-patina': string;
  '--accent-patina-hover': string;
  '--accent-patina-ink': string;
  '--accent-patina-tint': string;
  '--accent-patina-rule': string;

  '--signal-oxide': string;
  '--signal-oxide-text': string;
  '--signal-oxide-text-hover': string;
  '--signal-oxide-tint': string;
  '--signal-oxide-tint-hover': string;
  '--signal-oxide-rule': string;

  '--boundary-brass': string;
  '--boundary-brass-tint': string;
  '--boundary-brass-rule': string;

  '--banner-success-bg': string;
  '--banner-success-border': string;
  '--banner-success-accent': string;
  '--banner-success-ink': string;

  '--banner-error-bg': string;
  '--banner-error-border': string;
  '--banner-error-accent': string;
  '--banner-error-ink': string;

  '--banner-warning-bg': string;
  '--banner-warning-border': string;
  '--banner-warning-accent': string;
  '--banner-warning-ink': string;

  '--banner-info-bg': string;
  '--banner-info-border': string;
  '--banner-info-accent': string;
  '--banner-info-ink': string;
}

export type ThemeTokenKey = keyof ThemeTokens;

export interface ThemeRecipe {
  id: string;
  name: string;
  builtIn?: boolean;
  seeds: ThemeSeeds;
  grade: ThemeGrade;
  overrides: Partial<ThemeTokens>;
}

export interface PersistedThemeStore {
  version: 1;
  activeThemeId: string;
  customThemes: ThemeRecipe[];
  /** Unsaved or live edits on top of the active theme recipe */
  workingRecipe: ThemeRecipe;
}

export const ZERO_GRADE: ThemeGrade = {
  r: 0,
  g: 0,
  b: 0,
  brightness: 0,
  saturation: 0,
  contrast: 0,
};

export const DEFAULT_PRECISION_FOUNDRY_SEEDS: ThemeSeeds = {
  canvas: '#161716',
  ink: '#ecece8',
  accent: '#4ba391',
  warning: '#c2964f',
  danger: '#c95c57',
  info: '#4db6cc',
};

export const DEFAULT_PRECISION_FOUNDRY_TOKENS: ThemeTokens = {
  '--bg-rail': '#131413',
  '--bg-canvas': '#161716',
  '--bg-bench': '#1b1c1b',
  '--bg-elevated': '#222422',
  '--bg-hover': '#272927',
  '--border-rule': '#2c2e2c',
  '--border-strong': '#3d403d',

  '--ink-primary': '#ecece8',
  '--ink-secondary': '#a3a7a2',
  '--ink-muted': '#747873',
  '--ink-done': '#858984',
  '--ink-emphasis': '#d4d6d1',

  '--accent-patina': '#4ba391',
  '--accent-patina-hover': '#58b4a1',
  '--accent-patina-ink': '#0e1a17',
  '--accent-patina-tint': '#182623',
  '--accent-patina-rule': '#2e5e54',

  '--signal-oxide': '#c95c57',
  '--signal-oxide-text': '#e58d89',
  '--signal-oxide-text-hover': '#f5b4b0',
  '--signal-oxide-tint': '#281a19',
  '--signal-oxide-tint-hover': '#341f1e',
  '--signal-oxide-rule': '#693532',

  '--boundary-brass': '#c2964f',
  '--boundary-brass-tint': '#241f15',
  '--boundary-brass-rule': '#624d2b',

  '--banner-success-bg': '#15312b',
  '--banner-success-border': '#357d6e',
  '--banner-success-accent': '#53c4ad',
  '--banner-success-ink': '#c7f5ea',

  '--banner-error-bg': '#331918',
  '--banner-error-border': '#943e3a',
  '--banner-error-accent': '#e06560',
  '--banner-error-ink': '#fdd0cd',

  '--banner-warning-bg': '#2e2412',
  '--banner-warning-border': '#8c692e',
  '--banner-warning-accent': '#e0ad52',
  '--banner-warning-ink': '#fae0a8',

  '--banner-info-bg': '#182c32',
  '--banner-info-border': '#346e7d',
  '--banner-info-accent': '#4db6cc',
  '--banner-info-ink': '#d6f1f8',
};

export const BUILTIN_THEME_PRESETS: ThemeRecipe[] = [
  {
    id: 'precision-foundry',
    name: 'Precision Foundry',
    builtIn: true,
    seeds: { ...DEFAULT_PRECISION_FOUNDRY_SEEDS },
    grade: { ...ZERO_GRADE },
    overrides: {},
  },
  {
    id: 'cobalt-blueprint',
    name: 'Cobalt Blueprint',
    builtIn: true,
    seeds: {
      canvas: '#121821',
      ink: '#e7eef8',
      accent: '#4f9cf9',
      warning: '#d6a14c',
      danger: '#de6262',
      info: '#54c5dc',
    },
    grade: { ...ZERO_GRADE },
    overrides: {},
  },
  {
    id: 'warm-graphite',
    name: 'Warm Graphite',
    builtIn: true,
    seeds: {
      canvas: '#191715',
      ink: '#f1ebe4',
      accent: '#d4944e',
      warning: '#d9b54a',
      danger: '#d46055',
      info: '#63a9b8',
    },
    grade: { ...ZERO_GRADE },
    overrides: {},
  },
  {
    id: 'obsidian-violet',
    name: 'Obsidian Violet',
    builtIn: true,
    seeds: {
      canvas: '#14131a',
      ink: '#eceaf6',
      accent: '#9b82f3',
      warning: '#d1a054',
      danger: '#de6576',
      info: '#5bb4d8',
    },
    grade: { ...ZERO_GRADE },
    overrides: {},
  },
  {
    id: 'nordic-frost',
    name: 'Nordic Frost',
    builtIn: true,
    seeds: {
      canvas: '#f3f5f7',
      ink: '#171c22',
      accent: '#1b7f70',
      warning: '#b07219',
      danger: '#c23f3b',
      info: '#1f7a9c',
    },
    grade: { ...ZERO_GRADE },
    overrides: {},
  },
  {
    id: 'paper-drafting',
    name: 'Paper Drafting',
    builtIn: true,
    seeds: {
      canvas: '#f4f0e6',
      ink: '#221f1a',
      accent: '#2b7a69',
      warning: '#a86b18',
      danger: '#b84239',
      info: '#2e6f8e',
    },
    grade: { ...ZERO_GRADE },
    overrides: {},
  },
];

export const TOKEN_GROUPS: Array<{
  groupId: 'surfaces' | 'ink' | 'accent' | 'signal' | 'boundary' | 'banners';
  keys: ThemeTokenKey[];
}> = [
  {
    groupId: 'surfaces',
    keys: [
      '--bg-rail',
      '--bg-canvas',
      '--bg-bench',
      '--bg-elevated',
      '--bg-hover',
      '--border-rule',
      '--border-strong',
    ],
  },
  {
    groupId: 'ink',
    keys: [
      '--ink-primary',
      '--ink-secondary',
      '--ink-muted',
      '--ink-done',
      '--ink-emphasis',
    ],
  },
  {
    groupId: 'accent',
    keys: [
      '--accent-patina',
      '--accent-patina-hover',
      '--accent-patina-ink',
      '--accent-patina-tint',
      '--accent-patina-rule',
    ],
  },
  {
    groupId: 'signal',
    keys: [
      '--signal-oxide',
      '--signal-oxide-text',
      '--signal-oxide-text-hover',
      '--signal-oxide-tint',
      '--signal-oxide-tint-hover',
      '--signal-oxide-rule',
    ],
  },
  {
    groupId: 'boundary',
    keys: ['--boundary-brass', '--boundary-brass-tint', '--boundary-brass-rule'],
  },
  {
    groupId: 'banners',
    keys: [
      '--banner-success-bg',
      '--banner-success-border',
      '--banner-success-accent',
      '--banner-success-ink',
      '--banner-error-bg',
      '--banner-error-border',
      '--banner-error-accent',
      '--banner-error-ink',
      '--banner-warning-bg',
      '--banner-warning-border',
      '--banner-warning-accent',
      '--banner-warning-ink',
      '--banner-info-bg',
      '--banner-info-border',
      '--banner-info-accent',
      '--banner-info-ink',
    ],
  },
];

export const ALL_TOKEN_KEYS: ThemeTokenKey[] = TOKEN_GROUPS.flatMap((g) => g.keys);
export const SEED_KEYS: SeedKey[] = ['canvas', 'ink', 'accent', 'warning', 'danger', 'info'];

function isZeroGrade(grade: ThemeGrade): boolean {
  return (
    grade.r === 0 &&
    grade.g === 0 &&
    grade.b === 0 &&
    grade.brightness === 0 &&
    grade.saturation === 0 &&
    grade.contrast === 0
  );
}

function matchesDefaultSeeds(seeds: ThemeSeeds): boolean {
  return (
    normalizeHex(seeds.canvas) === DEFAULT_PRECISION_FOUNDRY_SEEDS.canvas &&
    normalizeHex(seeds.ink) === DEFAULT_PRECISION_FOUNDRY_SEEDS.ink &&
    normalizeHex(seeds.accent) === DEFAULT_PRECISION_FOUNDRY_SEEDS.accent &&
    normalizeHex(seeds.warning) === DEFAULT_PRECISION_FOUNDRY_SEEDS.warning &&
    normalizeHex(seeds.danger) === DEFAULT_PRECISION_FOUNDRY_SEEDS.danger &&
    normalizeHex(seeds.info) === DEFAULT_PRECISION_FOUNDRY_SEEDS.info
  );
}

export function applyGradeToSeed(
  hex: string,
  grade: ThemeGrade,
  role: 'canvas' | 'ink' | 'accent',
): string {
  const base = normalizeHex(hex) ?? '#161716';
  if (isZeroGrade(grade)) return base;

  const rgbScale = role === 'canvas' ? 0.55 : role === 'ink' ? 0.45 : 1.0;
  const rgb = hexToRgb(base);
  const shiftedRgb = {
    r: clamp(rgb.r + grade.r * rgbScale, 0, 255),
    g: clamp(rgb.g + grade.g * rgbScale, 0, 255),
    b: clamp(rgb.b + grade.b * rgbScale, 0, 255),
  };

  const hsl = rgbToHsl(shiftedRgb);
  const hasChroma = hsl.s > 2 || grade.r !== 0 || grade.g !== 0 || grade.b !== 0;
  const satScale = role === 'canvas' ? 0.45 : role === 'ink' ? 0.35 : 1.0;
  const lightScale = role === 'ink' ? 0.45 : 0.75;

  const nextS = hasChroma ? clamp(hsl.s + grade.saturation * satScale, 0, 100) : hsl.s;
  const nextL = clamp(hsl.l + grade.brightness * lightScale, 2, 98);
  return rgbToHex(hslToRgb({ h: hsl.h, s: nextS, l: nextL }));
}

export function bakeGradeIntoSeeds(seeds: ThemeSeeds, grade: ThemeGrade): ThemeSeeds {
  return {
    canvas: applyGradeToSeed(seeds.canvas, grade, 'canvas'),
    ink: applyGradeToSeed(seeds.ink, grade, 'ink'),
    accent: applyGradeToSeed(seeds.accent, grade, 'accent'),
    warning: applyGradeToSeed(seeds.warning, grade, 'accent'),
    danger: applyGradeToSeed(seeds.danger, grade, 'accent'),
    info: applyGradeToSeed(seeds.info, grade, 'accent'),
  };
}

export function deriveThemeTokens(recipe: Pick<ThemeRecipe, 'seeds' | 'grade' | 'overrides'>): {
  tokens: ThemeTokens;
  colorScheme: 'dark' | 'light';
} {
  if (matchesDefaultSeeds(recipe.seeds) && isZeroGrade(recipe.grade)) {
    const merged: ThemeTokens = {
      ...DEFAULT_PRECISION_FOUNDRY_TOKENS,
      ...sanitizeOverrides(recipe.overrides),
    };
    return {
      tokens: merged,
      colorScheme: isLightColor(merged['--bg-canvas']) ? 'light' : 'dark',
    };
  }

  const graded = bakeGradeIntoSeeds(recipe.seeds, recipe.grade);
  const canvas = graded.canvas;
  const ink = graded.ink;
  const accent = graded.accent;
  const warning = graded.warning;
  const danger = graded.danger;
  const info = graded.info;

  const lightMode = isLightColor(canvas);
  const contrastFactor = clamp(1 + recipe.grade.contrast / 55, 0.5, 1.65);

  const rail = lightMode
    ? mixHex(canvas, ink, clamp(0.045 * contrastFactor, 0.02, 0.14))
    : mixHex(canvas, '#000000', clamp(0.14 * contrastFactor, 0.06, 0.35));

  const bench = lightMode
    ? mixHex(canvas, '#ffffff', clamp(0.72 * contrastFactor, 0.45, 0.96))
    : mixHex(canvas, ink, clamp(0.026 * contrastFactor, 0.015, 0.09));

  const elevated = lightMode
    ? mixHex(canvas, '#ffffff', clamp(0.92, 0.7, 1.0))
    : mixHex(canvas, ink, clamp(0.056 * contrastFactor, 0.03, 0.14));

  const hover = lightMode
    ? mixHex(canvas, ink, clamp(0.065 * contrastFactor, 0.03, 0.16))
    : mixHex(canvas, ink, clamp(0.082 * contrastFactor, 0.045, 0.19));

  const borderRule = lightMode
    ? mixHex(canvas, ink, clamp(0.13 * contrastFactor, 0.07, 0.28))
    : mixHex(canvas, ink, clamp(0.105 * contrastFactor, 0.06, 0.24));

  const borderStrong = lightMode
    ? mixHex(canvas, ink, clamp(0.24 * contrastFactor, 0.14, 0.42))
    : mixHex(canvas, ink, clamp(0.185 * contrastFactor, 0.11, 0.36));

  const inkPrimary = ink;
  const inkSecondary = mixHex(ink, canvas, lightMode ? 0.32 : 0.34);
  const inkMuted = mixHex(ink, canvas, lightMode ? 0.49 : 0.56);
  const inkDone = mixHex(ink, canvas, lightMode ? 0.42 : 0.48);
  const inkEmphasis = mixHex(ink, canvas, 0.11);

  const accentHover = lightMode
    ? mixHex(accent, '#000000', 0.12)
    : mixHex(accent, '#ffffff', 0.11);
  const accentDarkInk = mixHex(accent, '#000000', 0.82);
  const accentInk = pickReadableInk(accent, accentDarkInk, '#f8faf8');
  const accentTint = lightMode
    ? mixHex(bench, accent, 0.12)
    : mixHex(rail, accent, 0.13);
  const accentRule = lightMode
    ? mixHex(bench, accent, 0.38)
    : mixHex(canvas, accent, 0.48);

  const oxideText = lightMode
    ? mixHex(danger, '#000000', 0.14)
    : mixHex(danger, '#ffffff', 0.34);
  const oxideTextHover = lightMode
    ? mixHex(danger, '#000000', 0.26)
    : mixHex(danger, '#ffffff', 0.56);
  const oxideTint = lightMode
    ? mixHex(bench, danger, 0.11)
    : mixHex(rail, danger, 0.12);
  const oxideTintHover = lightMode
    ? mixHex(bench, danger, 0.18)
    : mixHex(rail, danger, 0.19);
  const oxideRule = lightMode
    ? mixHex(bench, danger, 0.38)
    : mixHex(canvas, danger, 0.44);

  const brassTint = lightMode
    ? mixHex(bench, warning, 0.12)
    : mixHex(rail, warning, 0.11);
  const brassRule = lightMode
    ? mixHex(bench, warning, 0.38)
    : mixHex(canvas, warning, 0.44);

  const deriveBanner = (color: string) =>
    lightMode
      ? {
          bg: mixHex(bench, color, 0.14),
          border: mixHex(bench, color, 0.42),
          accent: color,
          ink: mixHex(color, '#000000', 0.52),
        }
      : {
          bg: mixHex(rail, color, 0.18),
          border: mixHex(canvas, color, 0.56),
          accent: mixHex(color, '#ffffff', 0.12),
          ink: mixHex(color, '#ffffff', 0.72),
        };

  const successBanner = deriveBanner(accent);
  const errorBanner = deriveBanner(danger);
  const warningBanner = deriveBanner(warning);
  const infoBanner = deriveBanner(info);

  const derived: ThemeTokens = {
    '--bg-rail': rail,
    '--bg-canvas': canvas,
    '--bg-bench': bench,
    '--bg-elevated': elevated,
    '--bg-hover': hover,
    '--border-rule': borderRule,
    '--border-strong': borderStrong,

    '--ink-primary': inkPrimary,
    '--ink-secondary': inkSecondary,
    '--ink-muted': inkMuted,
    '--ink-done': inkDone,
    '--ink-emphasis': inkEmphasis,

    '--accent-patina': accent,
    '--accent-patina-hover': accentHover,
    '--accent-patina-ink': accentInk,
    '--accent-patina-tint': accentTint,
    '--accent-patina-rule': accentRule,

    '--signal-oxide': danger,
    '--signal-oxide-text': oxideText,
    '--signal-oxide-text-hover': oxideTextHover,
    '--signal-oxide-tint': oxideTint,
    '--signal-oxide-tint-hover': oxideTintHover,
    '--signal-oxide-rule': oxideRule,

    '--boundary-brass': warning,
    '--boundary-brass-tint': brassTint,
    '--boundary-brass-rule': brassRule,

    '--banner-success-bg': successBanner.bg,
    '--banner-success-border': successBanner.border,
    '--banner-success-accent': successBanner.accent,
    '--banner-success-ink': successBanner.ink,

    '--banner-error-bg': errorBanner.bg,
    '--banner-error-border': errorBanner.border,
    '--banner-error-accent': errorBanner.accent,
    '--banner-error-ink': errorBanner.ink,

    '--banner-warning-bg': warningBanner.bg,
    '--banner-warning-border': warningBanner.border,
    '--banner-warning-accent': warningBanner.accent,
    '--banner-warning-ink': warningBanner.ink,

    '--banner-info-bg': infoBanner.bg,
    '--banner-info-border': infoBanner.border,
    '--banner-info-accent': infoBanner.accent,
    '--banner-info-ink': infoBanner.ink,
  };

  const merged: ThemeTokens = {
    ...derived,
    ...sanitizeOverrides(recipe.overrides),
  };

  return {
    tokens: merged,
    colorScheme: isLightColor(merged['--bg-canvas']) ? 'light' : 'dark',
  };
}

function sanitizeOverrides(raw: Partial<ThemeTokens> | undefined): Partial<ThemeTokens> {
  const out: Partial<ThemeTokens> = {};
  if (!raw) return out;
  for (const key of ALL_TOKEN_KEYS) {
    const val = raw[key];
    if (typeof val === 'string') {
      const normalized = normalizeHex(val);
      if (normalized) out[key] = normalized;
    }
  }
  return out;
}

export function sanitizeRecipe(raw: unknown, fallbackId = 'custom-theme'): ThemeRecipe | null {
  if (!raw || typeof raw !== 'object') return null;
  const obj = raw as Record<string, unknown>;
  const id = typeof obj.id === 'string' && obj.id.trim() ? obj.id.trim() : fallbackId;
  const name = typeof obj.name === 'string' && obj.name.trim() ? obj.name.trim() : 'Custom Theme';
  const rawSeeds = (obj.seeds && typeof obj.seeds === 'object' ? obj.seeds : {}) as Record<string, unknown>;

  const seeds: ThemeSeeds = {
    canvas: normalizeHex(String(rawSeeds.canvas ?? '')) ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.canvas,
    ink: normalizeHex(String(rawSeeds.ink ?? '')) ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.ink,
    accent: normalizeHex(String(rawSeeds.accent ?? '')) ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.accent,
    warning: normalizeHex(String(rawSeeds.warning ?? '')) ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.warning,
    danger: normalizeHex(String(rawSeeds.danger ?? '')) ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.danger,
    info: normalizeHex(String(rawSeeds.info ?? '')) ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.info,
  };

  const rawGrade = (obj.grade && typeof obj.grade === 'object' ? obj.grade : {}) as Record<string, unknown>;
  const grade: ThemeGrade = {
    r: clamp(Number(rawGrade.r ?? 0) || 0, -60, 60),
    g: clamp(Number(rawGrade.g ?? 0) || 0, -60, 60),
    b: clamp(Number(rawGrade.b ?? 0) || 0, -60, 60),
    brightness: clamp(Number(rawGrade.brightness ?? 0) || 0, -30, 30),
    saturation: clamp(Number(rawGrade.saturation ?? 0) || 0, -50, 50),
    contrast: clamp(Number(rawGrade.contrast ?? 0) || 0, -30, 30),
  };

  const overrides = sanitizeOverrides(
    obj.overrides && typeof obj.overrides === 'object'
      ? (obj.overrides as Partial<ThemeTokens>)
      : undefined,
  );

  return {
    id,
    name,
    builtIn: Boolean(obj.builtIn),
    seeds,
    grade,
    overrides,
  };
}

export function cloneRecipe(recipe: ThemeRecipe): ThemeRecipe {
  return {
    ...recipe,
    seeds: { ...recipe.seeds },
    grade: { ...recipe.grade },
    overrides: { ...recipe.overrides },
  };
}

export function applyThemeToDocument(
  recipe: Pick<ThemeRecipe, 'seeds' | 'grade' | 'overrides'>,
  root: HTMLElement | null = typeof document !== 'undefined' ? document.documentElement : null,
): { tokens: ThemeTokens; colorScheme: 'dark' | 'light' } {
  const result = deriveThemeTokens(recipe);
  if (root) {
    root.style.colorScheme = result.colorScheme;
    root.dataset.themeScheme = result.colorScheme;
    for (const key of ALL_TOKEN_KEYS) {
      root.style.setProperty(key, result.tokens[key]);
    }
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute('content', result.colorScheme);
    }
  }
  return result;
}

export function formatThemeCss(recipe: ThemeRecipe): string {
  const { tokens, colorScheme } = deriveThemeTokens(recipe);
  const lines = [
    `/* ModPort Theme: ${recipe.name} */`,
    ':root {',
    `  color-scheme: ${colorScheme};`,
  ];
  for (const group of TOKEN_GROUPS) {
    lines.push('');
    for (const key of group.keys) {
      lines.push(`  ${key}: ${tokens[key]};`);
    }
  }
  lines.push('}');
  return lines.join('\n');
}

export function formatThemeJson(recipe: ThemeRecipe): string {
  const { tokens, colorScheme } = deriveThemeTokens(recipe);
  return JSON.stringify(
    {
      schema: 'modport-theme/v1',
      id: recipe.id,
      name: recipe.name,
      colorScheme,
      seeds: recipe.seeds,
      grade: recipe.grade,
      overrides: recipe.overrides,
      tokens,
    },
    null,
    2,
  );
}

export function parseImportedThemeJson(rawText: string): ThemeRecipe | null {
  try {
    const parsed = JSON.parse(rawText) as Record<string, unknown>;
    if (!parsed || typeof parsed !== 'object') return null;
    if (parsed.seeds && typeof parsed.seeds === 'object') {
      const sanitized = sanitizeRecipe(parsed, `imported-${Date.now()}`);
      if (sanitized) {
        return { ...sanitized, builtIn: false };
      }
    }
    // Also accept raw { "--bg-canvas": "#..." } or { tokens: { ... } } payloads
    const tokenObj = (
      parsed.tokens && typeof parsed.tokens === 'object' ? parsed.tokens : parsed
    ) as Record<string, unknown>;
    const overrides = sanitizeOverrides(tokenObj as Partial<ThemeTokens>);
    if (Object.keys(overrides).length === 0) return null;
    const seeds: ThemeSeeds = {
      canvas: overrides['--bg-canvas'] ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.canvas,
      ink: overrides['--ink-primary'] ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.ink,
      accent: overrides['--accent-patina'] ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.accent,
      warning: overrides['--boundary-brass'] ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.warning,
      danger: overrides['--signal-oxide'] ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.danger,
      info: overrides['--banner-info-accent'] ?? DEFAULT_PRECISION_FOUNDRY_SEEDS.info,
    };
    return {
      id: `imported-${Date.now()}`,
      name: typeof parsed.name === 'string' && parsed.name.trim() ? parsed.name.trim() : 'Imported Theme',
      builtIn: false,
      seeds,
      grade: { ...ZERO_GRADE },
      overrides,
    };
  } catch {
    return null;
  }
}

export const THEME_STORAGE_KEY = 'modport:theme-studio:v1';

export function createDefaultStore(): PersistedThemeStore {
  const defaultPreset = cloneRecipe(BUILTIN_THEME_PRESETS[0]);
  return {
    version: 1,
    activeThemeId: defaultPreset.id,
    customThemes: [],
    workingRecipe: defaultPreset,
  };
}

export function loadThemeStore(): PersistedThemeStore {
  if (typeof window === 'undefined') return createDefaultStore();
  try {
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (!raw) return createDefaultStore();
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    const customRaw = Array.isArray(parsed.customThemes) ? parsed.customThemes : [];
    const customThemes = customRaw
      .map((item, idx) => sanitizeRecipe(item, `custom-${idx + 1}`))
      .filter((r): r is ThemeRecipe => r !== null)
      .map((r) => ({ ...r, builtIn: false }));

    const activeThemeId =
      typeof parsed.activeThemeId === 'string' && parsed.activeThemeId.trim()
        ? parsed.activeThemeId.trim()
        : BUILTIN_THEME_PRESETS[0].id;

    const working =
      sanitizeRecipe(parsed.workingRecipe, activeThemeId) ??
      cloneRecipe(
        customThemes.find((t) => t.id === activeThemeId) ??
          BUILTIN_THEME_PRESETS.find((t) => t.id === activeThemeId) ??
          BUILTIN_THEME_PRESETS[0],
      );

    return {
      version: 1,
      activeThemeId,
      customThemes,
      workingRecipe: working,
    };
  } catch {
    return createDefaultStore();
  }
}

export function saveThemeStore(store: PersistedThemeStore): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, JSON.stringify(store));
  } catch {
    // Ignore storage quota or private-mode restrictions
  }
}
