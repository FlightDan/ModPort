import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { isLightColor, normalizeHex } from './colorMath';
import {
  BUILTIN_THEME_PRESETS,
  ZERO_GRADE,
  applyThemeToDocument,
  bakeGradeIntoSeeds,
  cloneRecipe,
  deriveThemeTokens,
  loadThemeStore,
  saveThemeStore,
  type PersistedThemeStore,
  type SeedKey,
  type ThemeGrade,
  type ThemeRecipe,
  type ThemeTokenKey,
} from './themeEngine';

const MAX_UNDO = 40;

export function useThemeStudio() {
  const [store, setStore] = useState<PersistedThemeStore>(() => loadThemeStore());
  const [undoStack, setUndoStack] = useState<ThemeRecipe[]>([]);
  const lastDragCommitRef = useRef<number>(0);

  const { tokens, colorScheme } = useMemo(
    () => deriveThemeTokens(store.workingRecipe),
    [store.workingRecipe],
  );

  // Apply live CSS variables to document root and persist store
  useEffect(() => {
    applyThemeToDocument(store.workingRecipe);
    saveThemeStore(store);
  }, [store]);

  const allThemes = useMemo(
    () => [...BUILTIN_THEME_PRESETS, ...store.customThemes],
    [store.customThemes],
  );

  const activePreset = useMemo(
    () => allThemes.find((t) => t.id === store.activeThemeId) ?? BUILTIN_THEME_PRESETS[0],
    [allThemes, store.activeThemeId],
  );

  const pushHistory = useCallback((prevRecipe: ThemeRecipe, coalesceMs = 0) => {
    const now = Date.now();
    if (coalesceMs > 0 && now - lastDragCommitRef.current < coalesceMs) {
      return;
    }
    lastDragCommitRef.current = now;
    setUndoStack((stack) => [...stack.slice(-(MAX_UNDO - 1)), cloneRecipe(prevRecipe)]);
  }, []);

  const mutateWorking = useCallback(
    (updater: (prev: ThemeRecipe) => ThemeRecipe, coalesceMs = 0) => {
      setStore((prev) => {
        const nextWorking = updater(cloneRecipe(prev.workingRecipe));
        pushHistory(prev.workingRecipe, coalesceMs);
        return { ...prev, workingRecipe: nextWorking };
      });
    },
    [pushHistory],
  );

  const selectTheme = useCallback(
    (themeId: string) => {
      setStore((prev) => {
        const found = [...BUILTIN_THEME_PRESETS, ...prev.customThemes].find(
          (t) => t.id === themeId,
        );
        if (!found) return prev;
        pushHistory(prev.workingRecipe);
        return {
          ...prev,
          activeThemeId: found.id,
          workingRecipe: cloneRecipe(found),
        };
      });
    },
    [pushHistory],
  );

  const updateSeed = useCallback(
    (key: SeedKey, hex: string, coalesceMs = 450) => {
      const normalized = normalizeHex(hex);
      if (!normalized) return;
      mutateWorking((recipe) => {
        recipe.seeds[key] = normalized;
        return recipe;
      }, coalesceMs);
    },
    [mutateWorking],
  );

  const updateGrade = useCallback(
    (patch: Partial<ThemeGrade>, coalesceMs = 450) => {
      mutateWorking((recipe) => {
        recipe.grade = { ...recipe.grade, ...patch };
        return recipe;
      }, coalesceMs);
    },
    [mutateWorking],
  );

  const resetGrade = useCallback(() => {
    mutateWorking((recipe) => {
      recipe.grade = { ...ZERO_GRADE };
      return recipe;
    });
  }, [mutateWorking]);

  const bakeGrade = useCallback(() => {
    mutateWorking((recipe) => {
      recipe.seeds = bakeGradeIntoSeeds(recipe.seeds, recipe.grade);
      recipe.grade = { ...ZERO_GRADE };
      return recipe;
    });
  }, [mutateWorking]);

  const setTokenOverride = useCallback(
    (tokenKey: ThemeTokenKey, hex: string, coalesceMs = 450) => {
      const normalized = normalizeHex(hex);
      if (!normalized) return;
      mutateWorking((recipe) => {
        recipe.overrides[tokenKey] = normalized;
        return recipe;
      }, coalesceMs);
    },
    [mutateWorking],
  );

  const clearTokenOverride = useCallback(
    (tokenKey: ThemeTokenKey) => {
      mutateWorking((recipe) => {
        delete recipe.overrides[tokenKey];
        return recipe;
      });
    },
    [mutateWorking],
  );

  const clearAllOverrides = useCallback(() => {
    mutateWorking((recipe) => {
      recipe.overrides = {};
      return recipe;
    });
  }, [mutateWorking]);

  const flipLightDark = useCallback(() => {
    mutateWorking((recipe) => {
      const currentlyLight = isLightColor(recipe.seeds.canvas);
      if (currentlyLight) {
        recipe.seeds.canvas = '#161716';
        recipe.seeds.ink = '#ecece8';
      } else {
        recipe.seeds.canvas = '#f3f5f7';
        recipe.seeds.ink = '#171c22';
      }
      recipe.overrides = {};
      return recipe;
    });
  }, [mutateWorking]);

  const resetToActivePreset = useCallback(() => {
    setStore((prev) => {
      const found =
        [...BUILTIN_THEME_PRESETS, ...prev.customThemes].find((t) => t.id === prev.activeThemeId) ??
        BUILTIN_THEME_PRESETS[0];
      pushHistory(prev.workingRecipe);
      return {
        ...prev,
        workingRecipe: cloneRecipe(found),
      };
    });
  }, [pushHistory]);

  const saveTheme = useCallback((name: string, asNew: boolean) => {
    const cleanName = name.trim() || 'Custom Theme';
    setStore((prev) => {
      const existingCustom = prev.customThemes.find((t) => t.id === prev.activeThemeId);
      if (!asNew && existingCustom) {
        const updated: ThemeRecipe = {
          ...cloneRecipe(prev.workingRecipe),
          id: existingCustom.id,
          name: cleanName,
          builtIn: false,
        };
        return {
          ...prev,
          customThemes: prev.customThemes.map((t) => (t.id === existingCustom.id ? updated : t)),
          workingRecipe: cloneRecipe(updated),
        };
      }
      const newId = `custom-${Date.now()}`;
      const created: ThemeRecipe = {
        ...cloneRecipe(prev.workingRecipe),
        id: newId,
        name: cleanName,
        builtIn: false,
      };
      return {
        ...prev,
        activeThemeId: newId,
        customThemes: [...prev.customThemes, created],
        workingRecipe: cloneRecipe(created),
      };
    });
  }, []);

  const deleteCustomTheme = useCallback(
    (themeId: string) => {
      setStore((prev) => {
        const nextCustom = prev.customThemes.filter((t) => t.id !== themeId);
        const deletingActive = prev.activeThemeId === themeId;
        const fallback = BUILTIN_THEME_PRESETS[0];
        if (deletingActive) {
          pushHistory(prev.workingRecipe);
        }
        return {
          ...prev,
          activeThemeId: deletingActive ? fallback.id : prev.activeThemeId,
          customThemes: nextCustom,
          workingRecipe: deletingActive ? cloneRecipe(fallback) : prev.workingRecipe,
        };
      });
    },
    [pushHistory],
  );

  const importRecipe = useCallback(
    (imported: ThemeRecipe) => {
      setStore((prev) => {
        pushHistory(prev.workingRecipe);
        const newId = `custom-${Date.now()}`;
        const saved: ThemeRecipe = {
          ...cloneRecipe(imported),
          id: newId,
          builtIn: false,
        };
        return {
          ...prev,
          activeThemeId: newId,
          customThemes: [...prev.customThemes, saved],
          workingRecipe: cloneRecipe(saved),
        };
      });
    },
    [pushHistory],
  );

  const undo = useCallback(() => {
    setUndoStack((stack) => {
      if (stack.length === 0) return stack;
      const previous = stack[stack.length - 1];
      setStore((prev) => ({
        ...prev,
        workingRecipe: cloneRecipe(previous),
      }));
      return stack.slice(0, -1);
    });
  }, []);

  return {
    allThemes,
    activeThemeId: store.activeThemeId,
    activePreset,
    customThemes: store.customThemes,
    workingRecipe: store.workingRecipe,
    tokens,
    colorScheme,
    canUndo: undoStack.length > 0,
    selectTheme,
    updateSeed,
    updateGrade,
    resetGrade,
    bakeGrade,
    setTokenOverride,
    clearTokenOverride,
    clearAllOverrides,
    flipLightDark,
    resetToActivePreset,
    saveTheme,
    deleteCustomTheme,
    importRecipe,
    undo,
  };
}
