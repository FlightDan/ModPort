import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import zhCN from './locales/zh-CN.json';
import en from './locales/en.json';
import { setBridgeLanguageHeader } from '../api/transport';

export const resources = {
  'zh-CN': { translation: zhCN },
  en: { translation: en },
} as const;

export type AppLocale = keyof typeof resources;

if (!i18n.isInitialized) {
  void i18n.use(initReactI18next).init({
    resources,
    lng: 'zh-CN',
    fallbackLng: 'zh-CN',
    interpolation: {
      escapeValue: false,
    },
  });
}

export async function applyLocale(locale: AppLocale): Promise<void> {
  setBridgeLanguageHeader(locale);
  if (typeof document !== 'undefined') {
    document.documentElement.lang = locale;
  }
  await i18n.changeLanguage(locale);
}

export default i18n;
