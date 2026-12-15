import { Lock, Palette, Shield } from 'lucide-react';
import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import { Button, Input, cn } from '../ui/Primitives';

export function LoginPage({
  locale,
  onToggleLanguage,
  onToggleThemeStudio,
  themeStudioOpen,
  onAuthenticated,
}: {
  locale: 'zh-CN' | 'en';
  onToggleLanguage: () => void;
  onToggleThemeStudio?: () => void;
  themeStudioOpen?: boolean;
  onAuthenticated: () => void;
}) {
  const { t } = useTranslation();
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function handleSubmit(ev: React.FormEvent) {
    ev.preventDefault();
    if (!password.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.login(password);
      setPassword('');
      onAuthenticated();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-dvh flex-col items-center justify-center bg-canvas px-4 py-8 text-ink-primary">
      <div className="w-full max-w-[420px] rounded-[6px] border border-rule bg-bench p-6 shadow-xl">
        <div className="flex items-center justify-between gap-2 pb-5 border-b border-rule">
          <div className="flex items-center gap-2.5">
            <img
              src="./brand-icon.png"
              alt=""
              aria-hidden="true"
              width={32}
              height={32}
              draggable={false}
              className="h-8 w-8 shrink-0 select-none object-contain drop-shadow-[0_1px_2.5px_rgba(0,0,0,0.38)]"
            />
            <span className="text-[15px] font-semibold text-ink-primary">{t('app.name')}</span>
            <span className="font-mono text-[11px] text-ink-muted">{t('app.version')}</span>
          </div>
          <div className="flex items-center gap-1.5">
            {onToggleThemeStudio && (
              <button
                type="button"
                onClick={onToggleThemeStudio}
                title={t('themeStudio.openStudio')}
                aria-label={t('themeStudio.openStudio')}
                aria-pressed={Boolean(themeStudioOpen)}
                className={cn(
                  'foundry-btn inline-flex h-7 w-7 items-center justify-center rounded-[4px] border',
                  themeStudioOpen
                    ? 'border-patina-rule bg-patina-tint text-patina'
                    : 'border-rule bg-canvas text-ink-secondary hover:text-ink-primary',
                )}
              >
                <Palette className="h-3.5 w-3.5" />
              </button>
            )}
            <button
              type="button"
              onClick={onToggleLanguage}
              className="foundry-btn rounded-[4px] border border-rule bg-canvas px-2 py-1 text-[11px] text-ink-secondary hover:text-ink-primary"
            >
              {locale === 'zh-CN' ? '中文' : 'EN'}
            </button>
          </div>
        </div>

        <div className="mt-5">
          <h1 className="text-[16px] font-semibold text-ink-primary flex items-center gap-2">
            <Lock className="h-4 w-4 text-patina" />
            {t('login.title')}
          </h1>
          <p className="mt-1.5 text-[12px] text-ink-secondary leading-relaxed">
            {t('login.subtitle')}
          </p>
        </div>

        <form onSubmit={handleSubmit} className="mt-5 flex flex-col gap-3.5">
          <div className="flex flex-col gap-1.5">
            <label htmlFor="modport-login-password" className="text-[12px] font-medium text-ink-secondary">
              {t('login.passwordLabel')}
            </label>
            <Input
              id="modport-login-password"
              type="password"
              autoFocus
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={t('login.passwordPlaceholder')}
              className="font-mono"
            />
          </div>

          {error && (
            <div
              role="alert"
              className="rounded-[4px] border border-oxide-rule bg-oxide-tint px-3 py-2 text-[12px] text-oxide-text"
            >
              {error}
            </div>
          )}

          <Button type="submit" variant="primary" disabled={busy || !password.trim()} className="w-full">
            {busy ? t('login.submitting') : t('login.submit')}
          </Button>
        </form>

        <div className="mt-5 rounded-[4px] border border-rule bg-canvas p-3 text-[11.5px] leading-relaxed text-ink-muted flex gap-2">
          <Shield className="h-4 w-4 shrink-0 text-patina mt-0.5" />
          <span>{t('login.boundaryNote')}</span>
        </div>
      </div>
    </div>
  );
}
