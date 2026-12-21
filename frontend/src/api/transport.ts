import type {
  LocalGitSelection,
  LocalInstancesSelection,
  LocalJavaSelection,
  LocalSourceSelection,
  RunDetail,
  UpdateStatus,
} from './types';

export interface SseSubscriptionHandlers {
  onSnapshot: (detail: RunDetail) => void;
  onStatusChange?: (status: 'connecting' | 'connected' | 'reconnecting') => void;
}

export interface PlatformBridge {
  readonly isDesktopNative: boolean;
  request<T>(method: 'GET' | 'POST', path: string, body?: unknown): Promise<T>;
  subscribeRunEvents(runId: string, handlers: SseSubscriptionHandlers): () => void;
  getLanguage(): Promise<'zh-CN' | 'en'>;
  setLanguage(lang: 'zh-CN' | 'en'): Promise<'zh-CN' | 'en'>;
  selectSourceDirectory(): Promise<LocalSourceSelection>;
  selectJavaDirectory(): Promise<LocalJavaSelection>;
  selectGitDirectory(): Promise<LocalGitSelection>;
  selectInstancesDirectory(): Promise<LocalInstancesSelection>;
  openJavaDownloadPage(mirror?: 'tuna' | 'adoptium'): Promise<{ opened: boolean }>;
  openGitDownloadPage(mirror?: 'npmmirror' | 'huaweicloud' | 'github'): Promise<{ opened: boolean }>;
  openWorkspace(instanceId: string): Promise<{ opened: boolean }>;
  openArtifacts(instanceId: string): Promise<{ opened: boolean }>;
  openDataDirectory(): Promise<{ opened: boolean }>;
  openContributionLink(url: string): Promise<{ opened: boolean }>;
  getUpdateStatus(): Promise<UpdateStatus>;
  checkForUpdates(): Promise<UpdateStatus>;
  openUpdateDownload(): Promise<{ opened: boolean }>;
}

export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status = 0) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

declare global {
  interface Window {
    __TAURI_INTERNALS__?: Record<string, unknown>;
  }
}

let activeLanguage: 'zh-CN' | 'en' = 'zh-CN';

export function setBridgeLanguageHeader(lang: 'zh-CN' | 'en'): void {
  activeLanguage = lang;
}

export function isTauriRuntime(): boolean {
  return typeof window !== 'undefined' && typeof window.__TAURI_INTERNALS__ === 'object' && window.__TAURI_INTERNALS__ !== null;
}

const DEFAULT_UPDATE_STATUS: UpdateStatus = {
  status: 'idle',
  currentVersion: '2.0.0',
  latestVersion: null,
  releaseUrl: null,
  checkedAt: null,
  errorCode: null,
};

function normalizeLang(value: string | null | undefined): 'zh-CN' | 'en' {
  if (typeof value === 'string' && /^zh(?:[-_]|$)/i.test(value)) {
    return 'zh-CN';
  }
  return 'en';
}

class TauriTransport implements PlatformBridge {
  readonly isDesktopNative = true;

  private async invoke<T>(cmd: string, args?: Record<string, unknown>): Promise<T> {
    const core = await import('@tauri-apps/api/core');
    return core.invoke<T>(cmd, args);
  }

  async request<T>(method: 'GET' | 'POST', path: string, body?: unknown): Promise<T> {
    try {
      return await this.invoke<T>('modport_request', {
        method,
        path,
        body: body === undefined ? null : body,
        language: activeLanguage,
      });
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      throw new ApiError(msg, 0);
    }
  }

  subscribeRunEvents(runId: string, handlers: SseSubscriptionHandlers): () => void {
    let disposed = false;
    let subscriptionId: string | null = null;
    let unlistenFn: (() => void) | null = null;
    handlers.onStatusChange?.('connecting');

    void (async () => {
      try {
        const eventMod = await import('@tauri-apps/api/event');
        if (disposed) return;
        unlistenFn = await eventMod.listen<{
          subscription_id: string;
          event: string;
          data?: RunDetail;
          status?: 'connected' | 'reconnecting';
        }>('modport:sse', (ev) => {
          if (disposed) return;
          const payload = ev.payload;
          if (!payload || (subscriptionId && payload.subscription_id !== subscriptionId)) {
            return;
          }
          if (payload.event === 'run_snapshot' && payload.data) {
            handlers.onStatusChange?.('connected');
            handlers.onSnapshot(payload.data);
          } else if (payload.event === 'status' && payload.status) {
            handlers.onStatusChange?.(payload.status);
          }
        });
        if (disposed) {
          unlistenFn();
          return;
        }
        subscriptionId = await this.invoke<string>('modport_subscribe_sse', {
          runId,
          language: activeLanguage,
        });
        if (disposed && subscriptionId) {
          void this.invoke('modport_unsubscribe_sse', { subscriptionId }).catch(() => {});
        }
      } catch {
        if (!disposed) {
          handlers.onStatusChange?.('reconnecting');
        }
      }
    })();

    return () => {
      disposed = true;
      if (unlistenFn) {
        unlistenFn();
        unlistenFn = null;
      }
      if (subscriptionId) {
        const id = subscriptionId;
        subscriptionId = null;
        void this.invoke('modport_unsubscribe_sse', { subscriptionId: id }).catch(() => {});
      }
    };
  }

  async getLanguage(): Promise<'zh-CN' | 'en'> {
    try {
      const lang = await this.invoke<string>('modport_get_language');
      return normalizeLang(lang);
    } catch {
      return 'zh-CN';
    }
  }

  async setLanguage(lang: 'zh-CN' | 'en'): Promise<'zh-CN' | 'en'> {
    activeLanguage = lang;
    try {
      const saved = await this.invoke<string>('modport_set_language', { language: lang });
      return normalizeLang(saved);
    } catch {
      return lang;
    }
  }

  async selectSourceDirectory(): Promise<LocalSourceSelection> {
    return this.invoke<LocalSourceSelection>('modport_select_source_directory', {
      language: activeLanguage,
    });
  }

  async selectJavaDirectory(): Promise<LocalJavaSelection> {
    return this.invoke<LocalJavaSelection>('modport_select_java_directory', {
      language: activeLanguage,
    });
  }

  async selectGitDirectory(): Promise<LocalGitSelection> {
    return this.invoke<LocalGitSelection>('modport_select_git_directory', {
      language: activeLanguage,
    });
  }

  async selectInstancesDirectory(): Promise<LocalInstancesSelection> {
    return this.invoke<LocalInstancesSelection>('modport_select_instances_directory', {
      language: activeLanguage,
    });
  }

  async openJavaDownloadPage(mirror?: 'tuna' | 'adoptium'): Promise<{ opened: boolean }> {
    return this.invoke<{ opened: boolean }>('modport_open_java_download_page', {
      mirror: mirror ?? null,
    });
  }

  async openGitDownloadPage(mirror?: 'npmmirror' | 'huaweicloud' | 'github'): Promise<{ opened: boolean }> {
    return this.invoke<{ opened: boolean }>('modport_open_git_download_page', {
      mirror: mirror ?? null,
    });
  }

  async openWorkspace(instanceId: string): Promise<{ opened: boolean }> {
    return this.invoke<{ opened: boolean }>('modport_open_workspace', { instanceId });
  }

  async openArtifacts(instanceId: string): Promise<{ opened: boolean }> {
    return this.invoke<{ opened: boolean }>('modport_open_artifacts', { instanceId });
  }

  async openDataDirectory(): Promise<{ opened: boolean }> {
    return this.invoke<{ opened: boolean }>('modport_open_data_directory');
  }

  async openContributionLink(url: string): Promise<{ opened: boolean }> {
    return this.invoke<{ opened: boolean }>('modport_open_contribution_link', { url });
  }

  async getUpdateStatus(): Promise<UpdateStatus> {
    try {
      return await this.invoke<UpdateStatus>('modport_get_update_status');
    } catch {
      return DEFAULT_UPDATE_STATUS;
    }
  }

  async checkForUpdates(): Promise<UpdateStatus> {
    return this.invoke<UpdateStatus>('modport_check_for_updates');
  }

  async openUpdateDownload(): Promise<{ opened: boolean }> {
    return this.invoke<{ opened: boolean }>('modport_open_update_download');
  }
}

class BrowserTransport implements PlatformBridge {
  readonly isDesktopNative = false;

  async request<T>(method: 'GET' | 'POST', path: string, body?: unknown): Promise<T> {
    const headers: Record<string, string> = {
      'Accept-Language': activeLanguage,
    };
    const init: RequestInit = {
      method,
      credentials: 'same-origin',
      cache: 'no-store',
      headers,
    };
    if (method === 'POST') {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body ?? {});
    }
    const response = await fetch(path, init);
    const text = await response.text();
    let parsed: unknown = null;
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        throw new ApiError(`Invalid response (${response.status})`, response.status);
      }
    }
    if (!response.ok) {
      const errMsg =
        parsed && typeof parsed === 'object' && 'error' in parsed && typeof (parsed as { error: unknown }).error === 'string'
          ? (parsed as { error: string }).error
          : `Request failed (${response.status})`;
      throw new ApiError(errMsg, response.status);
    }
    return parsed as T;
  }

  subscribeRunEvents(runId: string, handlers: SseSubscriptionHandlers): () => void {
    if (typeof EventSource === 'undefined') {
      return () => {};
    }
    handlers.onStatusChange?.('connecting');
    const url = `/api/runs/${encodeURIComponent(runId)}/events`;
    const es = new EventSource(url, { withCredentials: true });
    es.onopen = () => {
      handlers.onStatusChange?.('connected');
    };
    es.addEventListener('run_snapshot', (event) => {
      try {
        const parsed = JSON.parse((event as MessageEvent<string>).data) as RunDetail;
        handlers.onStatusChange?.('connected');
        handlers.onSnapshot(parsed);
      } catch {
        // Ignore malformed SSE payload
      }
    });
    es.onerror = () => {
      handlers.onStatusChange?.('reconnecting');
    };
    return () => {
      es.close();
    };
  }

  async getLanguage(): Promise<'zh-CN' | 'en'> {
    try {
      const saved = window.localStorage.getItem('modport.language');
      if (saved) return normalizeLang(saved);
    } catch {
      // Ignore storage errors
    }
    return normalizeLang(typeof navigator !== 'undefined' ? navigator.language : 'zh-CN');
  }

  async setLanguage(lang: 'zh-CN' | 'en'): Promise<'zh-CN' | 'en'> {
    activeLanguage = lang;
    try {
      window.localStorage.setItem('modport.language', lang);
    } catch {
      // Ignore storage errors
    }
    return lang;
  }

  async selectSourceDirectory(): Promise<LocalSourceSelection> {
    throw new ApiError('Local folder selection requires the ModPort desktop app.');
  }

  async selectJavaDirectory(): Promise<LocalJavaSelection> {
    throw new ApiError('Local JDK folder selection requires the ModPort desktop app.');
  }

  async selectGitDirectory(): Promise<LocalGitSelection> {
    throw new ApiError('Local Git folder selection requires the ModPort desktop app.');
  }

  async selectInstancesDirectory(): Promise<LocalInstancesSelection> {
    throw new ApiError('Instances folder selection requires the ModPort desktop app.');
  }

  async openJavaDownloadPage(mirror?: 'tuna' | 'adoptium'): Promise<{ opened: boolean }> {
    const url =
      mirror === 'tuna'
        ? 'https://mirrors.tuna.tsinghua.edu.cn/Adoptium/21/jdk/'
        : 'https://adoptium.net/temurin/releases/?version=21';
    window.open(url, '_blank', 'noopener,noreferrer');
    return { opened: true };
  }

  async openGitDownloadPage(mirror?: 'npmmirror' | 'huaweicloud' | 'github'): Promise<{ opened: boolean }> {
    const url =
      mirror === 'npmmirror'
        ? 'https://registry.npmmirror.com/-/binary/git-for-windows/'
        : mirror === 'huaweicloud'
          ? 'https://repo.huaweicloud.com/git-for-windows/'
          : 'https://git-scm.com/downloads';
    window.open(url, '_blank', 'noopener,noreferrer');
    return { opened: true };
  }

  async openWorkspace(_instanceId: string): Promise<{ opened: boolean }> {
    throw new ApiError('Opening local workspace requires the ModPort desktop app.');
  }

  async openArtifacts(_instanceId: string): Promise<{ opened: boolean }> {
    throw new ApiError('Opening local artifacts requires the ModPort desktop app.');
  }

  async openDataDirectory(): Promise<{ opened: boolean }> {
    throw new ApiError('Opening data directory requires the ModPort desktop app.');
  }

  async openContributionLink(url: string): Promise<{ opened: boolean }> {
    window.open(url, '_blank', 'noopener,noreferrer');
    return { opened: true };
  }

  async getUpdateStatus(): Promise<UpdateStatus> {
    return DEFAULT_UPDATE_STATUS;
  }

  async checkForUpdates(): Promise<UpdateStatus> {
    return DEFAULT_UPDATE_STATUS;
  }

  async openUpdateDownload(): Promise<{ opened: boolean }> {
    return { opened: false };
  }
}

let cachedBridge: PlatformBridge | null = null;

export function getBridge(): PlatformBridge {
  if (!cachedBridge) {
    cachedBridge = isTauriRuntime() ? new TauriTransport() : new BrowserTransport();
  }
  return cachedBridge;
}

export function setBridgeForTest(bridge: PlatformBridge | null): void {
  cachedBridge = bridge;
}
