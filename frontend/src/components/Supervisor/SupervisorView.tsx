import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  Check,
  Copy,
  Eye,
  FileText,
  ImagePlus,
  MessageSquare,
  MessageSquarePlus,
  PanelRight,
  Plus,
  Send,
  Settings,
  X,
} from 'lucide-react';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import type {
  Capabilities,
  ChatAttachmentMeta,
  ChatMessage,
  ModelConfig,
  RunDetail,
} from '../../api/types';
import { formatClock, formatDuration, formatTokens, generateUuidHex } from '../../lib/format';
import {
  RAIL_PHASES,
  computePhaseStates,
  extractWorkbenchTasks,
  isFaultState,
  type NormalizedTaskState,
  type WorkbenchTask,
} from '../../lib/stageMap';
import { Button, StatusPill, cn } from '../ui/Primitives';

export const DEFAULT_SUPERVISOR_THREAD_ID = 'default';

export function normalizeSupervisorThreadId(raw: string | null | undefined): string {
  const trimmed = (raw || '').trim();
  return trimmed || DEFAULT_SUPERVISOR_THREAD_ID;
}

export function createSupervisorThreadId(): string {
  return `t-${generateUuidHex().slice(0, 12)}`;
}

const KNOWN_ALLOWLISTED_ARTIFACTS = new Set([
  'manifest-alignment-report.json',
  'neoforge-server-probe-report.json',
  'neoforge-client-probe-report.json',
  'mixin-target-check.json',
  'delivery-report.json',
  'locked-manifest.json',
]);

export const MAX_CHAT_IMAGES = 4;
export const MAX_CHAT_IMAGE_BYTES = 5 * 1024 * 1024;
export const MAX_CHAT_TOTAL_IMAGE_BYTES = 12 * 1024 * 1024;

const ALLOWED_IMAGE_MIMES = new Set([
  'image/png',
  'image/jpeg',
  'image/webp',
  'image/gif',
]);

const EXT_TO_IMAGE_MIME: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  webp: 'image/webp',
  gif: 'image/gif',
};

const MULTIMODAL_UNSUPPORTED_FALLBACK_RE =
  /unknown variant [`'"]?image(?:_url)?[`'"]?|does not support (?:image|vision|multimodal)|doesn't support (?:image|vision|multimodal)|image_url.*(?:not supported|only supported)|vision (?:is )?not supported|multimodal.*not supported|only supports text|content (?:field )?must be a string|不支持(?:图片|图像|多模态|视觉)|非视觉模型|仅支持文本/i;

export interface PendingChatImage {
  id: string;
  name: string;
  mime_type: string;
  size_bytes: number;
  data_base64: string;
  preview_url: string;
}

const MAX_PREVIEW_CACHE_ENTRIES = 128;
const chatAttachmentPreviewCache = new Map<string, string>();

function attachmentCacheKey(runId: string, attachmentId: string): string {
  return `${runId}:${attachmentId}`;
}

export function seedChatAttachmentPreview(
  runId: string,
  attachmentId: string,
  dataUrl: string,
): void {
  const key = attachmentCacheKey(runId, attachmentId);
  if (chatAttachmentPreviewCache.has(key)) {
    chatAttachmentPreviewCache.delete(key);
  }
  chatAttachmentPreviewCache.set(key, dataUrl);
  if (chatAttachmentPreviewCache.size > MAX_PREVIEW_CACHE_ENTRIES) {
    const oldest = chatAttachmentPreviewCache.keys().next().value;
    if (oldest) {
      chatAttachmentPreviewCache.delete(oldest);
    }
  }
}

export function clearChatAttachmentPreviewCache(): void {
  chatAttachmentPreviewCache.clear();
}

function normalizeImageMime(file: File): string | null {
  const raw = (file.type || '').trim().toLowerCase();
  const normalized = raw === 'image/jpg' ? 'image/jpeg' : raw;
  if (ALLOWED_IMAGE_MIMES.has(normalized)) {
    return normalized;
  }
  const ext = (file.name.split('.').pop() || '').trim().toLowerCase();
  return EXT_TO_IMAGE_MIME[ext] ?? null;
}

function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        resolve(reader.result);
      } else {
        reject(new Error('Failed to read file'));
      }
    };
    reader.onerror = () => reject(reader.error ?? new Error('Failed to read file'));
    reader.readAsDataURL(file);
  });
}

function resolveSupervisorModelFromPolicy(policy: ModelConfig | null | undefined): string | null {
  if (!policy) return null;
  return (
    policy.roles?.supervisor?.model ||
    policy.roles?.planner?.model ||
    policy.default?.model ||
    null
  );
}

function isMultimodalUnsupportedMessage(
  msg: ChatMessage,
  previousUserMsg: ChatMessage | null,
): boolean {
  if (msg.error_code === 'multimodal_unsupported') {
    return true;
  }
  if (
    msg.state === 'failed' &&
    (previousUserMsg?.attachments?.length ?? 0) > 0 &&
    MULTIMODAL_UNSUPPORTED_FALLBACK_RE.test(msg.content)
  ) {
    return true;
  }
  return false;
}

function ChatAttachmentThumb({
  runId,
  attachment,
  onInspect,
}: {
  runId: string;
  attachment: ChatAttachmentMeta;
  onInspect: (src: string, name: string) => void;
}) {
  const { t } = useTranslation();
  const key = attachmentCacheKey(runId, attachment.id);
  const [src, setSrc] = useState<string | null>(() => chatAttachmentPreviewCache.get(key) ?? null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const cached = chatAttachmentPreviewCache.get(key);
    if (cached) {
      setSrc(cached);
      setFailed(false);
      return undefined;
    }
    let cancelled = false;
    setSrc(null);
    setFailed(false);
    void api
      .getChatAttachment(runId, attachment.id)
      .then((res) => {
        if (cancelled) return;
        seedChatAttachmentPreview(runId, attachment.id, res.data_url);
        setSrc(res.data_url);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [attachment.id, key, runId]);

  if (failed) {
    return (
      <div className="flex h-24 w-32 flex-col items-center justify-center gap-1 rounded-[6px] border border-rule bg-canvas/80 px-2 text-center text-[11px] text-ink-muted">
        <AlertCircle className="h-3.5 w-3.5 text-oxide-text" />
        <span className="truncate max-w-full">{attachment.name}</span>
        <span className="text-[10px]">{t('supervisor.imageLoadFailed')}</span>
      </div>
    );
  }

  if (!src) {
    return (
      <div
        aria-label={t('supervisor.imageLoading')}
        className="flex h-24 w-32 items-center justify-center rounded-[6px] border border-rule bg-canvas/70 text-[11px] text-ink-muted animate-pulse"
      >
        {t('supervisor.imageLoading')}
      </div>
    );
  }

  return (
    <button
      type="button"
      aria-label={t('supervisor.openImagePreview', { name: attachment.name })}
      title={attachment.name}
      onClick={() => onInspect(src, attachment.name)}
      className="group relative overflow-hidden rounded-[6px] border border-rule bg-canvas/80 hover:border-patina-rule focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-patina transition-colors"
    >
      <img
        src={src}
        alt={attachment.name}
        className="block h-24 max-w-[180px] min-w-[72px] object-cover"
      />
      <span className="pointer-events-none absolute inset-x-0 bottom-0 truncate bg-black/65 px-1.5 py-0.5 text-[10px] text-white/90 opacity-0 group-hover:opacity-100 transition-opacity">
        {attachment.name}
      </span>
    </button>
  );
}

function artifactFilename(rawPath: string): string | null {
  const base = rawPath.split('/').pop() || rawPath;
  return KNOWN_ALLOWLISTED_ARTIFACTS.has(base) ? base : null;
}

function extractReferencedArtifact(text: string): string | null {
  const match = text.match(
    /(manifest-alignment-report\.json|neoforge-server-probe-report\.json|neoforge-client-probe-report\.json|mixin-target-check\.json|delivery-report\.json|locked-manifest\.json)/,
  );
  return match ? match[1] : null;
}

function parseUserMessageCitation(content: string): { citedNode: string | null; body: string } {
  const match = content.match(/^\[Node:\s*([^\]]+)\]\n([\s\S]*)$/);
  if (!match) {
    return { citedNode: null, body: content };
  }
  return { citedNode: match[1].trim(), body: match[2] };
}

function taskPriorityRank(state: NormalizedTaskState): number {
  if (state === 'failed' || state === 'blocked') return 0;
  if (state === 'running') return 1;
  if (state === 'queued') return 2;
  if (state === 'completed') return 3;
  return 4;
}

function dotToneClass(state: NormalizedTaskState): string {
  if (state === 'failed' || state === 'blocked') return 'bg-oxide';
  if (state === 'running') return 'bg-patina status-dot-running';
  if (state === 'completed') return 'bg-ink-done';
  return 'bg-ink-muted';
}

interface ReportEntry {
  key: string;
  label: string;
  artifactName: string;
}

function collectRunReports(run: RunDetail, tasks: WorkbenchTask[]): ReportEntry[] {
  const entries: ReportEntry[] = [];
  const seen = new Set<string>();

  const pushArtifact = (name: string | null) => {
    if (!name || seen.has(name)) return;
    seen.add(name);
    entries.push({ key: name, label: name, artifactName: name });
  };

  const delivery = run.delivery;
  if (delivery?.gates) {
    for (const gate of delivery.gates) {
      if (gate.available) {
        pushArtifact(artifactFilename(gate.artifact));
      }
    }
  }
  if (delivery?.mixin_check_available) {
    pushArtifact('mixin-target-check.json');
  }
  for (const tk of tasks) {
    for (const art of tk.artifacts) {
      pushArtifact(artifactFilename(art.path));
    }
    for (const p of tk.paths) {
      pushArtifact(artifactFilename(p));
    }
  }

  return entries;
}

export function SupervisorView({
  run,
  capabilities,
  globalModelConfig,
  activeThreadId: controlledThreadId,
  draftThreadIds: controlledDraftThreads,
  onSelectThread,
  onNewThread,
  autoFocusNonce = 0,
  draftText,
  onChangeDraftText,
  attachedNodeId,
  onChangeAttachedNodeId,
  attachedImages: controlledImages,
  onChangeAttachedImages,
  sending,
  onSend,
  onBackToWorkbench,
  onPrefillRework,
  onLocateNode,
  onOpenArtifact,
  onOpenModelSettings,
  onNotify,
}: {
  run: RunDetail | null;
  capabilities: Capabilities;
  globalModelConfig?: ModelConfig | null;
  activeThreadId?: string | null;
  draftThreadIds?: string[];
  onSelectThread?: (threadId: string) => void;
  onNewThread?: () => void;
  autoFocusNonce?: number;
  draftText: string;
  onChangeDraftText: (text: string) => void;
  attachedNodeId: string | null;
  onChangeAttachedNodeId: (nodeId: string | null) => void;
  attachedImages?: PendingChatImage[];
  onChangeAttachedImages?: (images: PendingChatImage[]) => void;
  sending: boolean;
  onSend: (
    content: string,
    images?: PendingChatImage[],
    threadId?: string,
  ) => Promise<boolean | void>;
  onBackToWorkbench: () => void;
  onPrefillRework: (instructions: string, targetTask: WorkbenchTask | null) => void;
  onLocateNode: (taskId: string) => void;
  onOpenArtifact: (filename: string) => void;
  onOpenModelSettings?: () => void;
  onNotify?: (kind: 'info' | 'success' | 'error' | 'warning', text: string) => void;
}) {
  const { t } = useTranslation();
  const [pickerOpen, setPickerOpen] = useState(false);
  const [desktopRailOpen, setDesktopRailOpen] = useState(true);
  const [mobileRailOpen, setMobileRailOpen] = useState(false);
  const [copiedMsgId, setCopiedMsgId] = useState<string | null>(null);
  const [localImages, setLocalImages] = useState<PendingChatImage[]>([]);
  const [localActiveThreadId, setLocalActiveThreadId] = useState<string | null>(null);
  const [localDraftThreadIds, setLocalDraftThreadIds] = useState<string[]>([]);
  const [localFocusNonce, setLocalFocusNonce] = useState(0);
  const [imageError, setImageError] = useState<string | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const [previewLightbox, setPreviewLightbox] = useState<{ src: string; name: string } | null>(null);

  const attachedImages = controlledImages ?? localImages;
  const setAttachedImages = (next: PendingChatImage[]) => {
    if (onChangeAttachedImages) {
      onChangeAttachedImages(next);
    } else {
      setLocalImages(next);
    }
  };

  useEffect(() => {
    setLocalActiveThreadId(null);
    setLocalDraftThreadIds([]);
  }, [run?.id]);

  const pickerContainerRef = useRef<HTMLDivElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const threadEndRef = useRef<HTMLDivElement | null>(null);

  const tasks = useMemo(() => extractWorkbenchTasks(run), [run]);
  const sortedTasks = useMemo(
    () => [...tasks].sort((a, b) => taskPriorityRank(a.state) - taskPriorityRank(b.state)),
    [tasks],
  );
  const phaseStates = useMemo(() => computePhaseStates(run, tasks), [run, tasks]);
  const attachedTask = useMemo(
    () => (attachedNodeId ? tasks.find((tk) => tk.id === attachedNodeId) ?? null : null),
    [attachedNodeId, tasks],
  );
  const reportEntries = useMemo(
    () => (run ? collectRunReports(run, tasks) : []),
    [run, tasks],
  );

  // Close node-citation popover on outside pointerdown or Escape
  useEffect(() => {
    if (!pickerOpen) return undefined;
    const onPointerDown = (ev: PointerEvent) => {
      if (pickerContainerRef.current && !pickerContainerRef.current.contains(ev.target as Node)) {
        setPickerOpen(false);
      }
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        setPickerOpen(false);
      }
    };
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [pickerOpen]);

  // Close image preview lightbox on Escape
  useEffect(() => {
    if (!previewLightbox) return undefined;
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        setPreviewLightbox(null);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [previewLightbox]);

  // Auto-grow composer textarea smoothly without manual resize grip
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    if (el.scrollHeight > 0) {
      el.style.height = `${Math.min(el.scrollHeight, 220)}px`;
    }
  }, [draftText]);

  const allMessages = useMemo(() => run?.messages ?? [], [run?.messages]);
  const draftThreadIds = controlledDraftThreads ?? localDraftThreadIds;

  const threads = useMemo(() => {
    const byId = new Map<string, ChatMessage[]>();
    for (const msg of allMessages) {
      const tid = normalizeSupervisorThreadId(msg.thread_id);
      const list = byId.get(tid);
      if (list) list.push(msg);
      else byId.set(tid, [msg]);
    }
    const orderRank = new Map<string, number>();
    draftThreadIds.forEach((tid, idx) => {
      const norm = normalizeSupervisorThreadId(tid);
      if (!byId.has(norm)) {
        byId.set(norm, []);
      }
      orderRank.set(norm, idx + 1);
    });
    if (byId.size === 0) {
      byId.set(DEFAULT_SUPERVISOR_THREAD_ID, []);
    }

    const list = Array.from(byId.entries()).map(([id, msgs]) => {
      const firstUser = msgs.find((m) => m.role === 'user') ?? null;
      const parsedFirst = firstUser ? parseUserMessageCitation(firstUser.content) : null;
      const rawSnippet = parsedFirst?.body.replace(/\s+/g, ' ').trim() || '';
      const firstAtt = firstUser?.attachments?.[0]?.name || '';
      const title =
        rawSnippet
          ? rawSnippet.length > 36
            ? `${rawSnippet.slice(0, 36)}…`
            : rawSnippet
          : firstAtt
            ? firstAtt
            : msgs.length === 0
              ? t('supervisor.newConversationTitle')
              : t('supervisor.imageOnlyConversation');
      const turnCount = msgs.filter((m) => m.role === 'user').length;
      const latestCreated = msgs.reduce(
        (acc, m) => (typeof m.created === 'number' && m.created > acc ? m.created : acc),
        0,
      );
      const isBlankDraft = msgs.length === 0 && orderRank.has(id);
      return {
        id,
        messages: msgs,
        title,
        turnCount,
        latestCreated,
        draftRank: orderRank.get(id) ?? 0,
        isBlankDraft,
      };
    });

    list.sort((a, b) => {
      if (a.isBlankDraft !== b.isBlankDraft) return a.isBlankDraft ? -1 : 1;
      if (a.isBlankDraft && b.isBlankDraft) return b.draftRank - a.draftRank;
      if (b.latestCreated !== a.latestCreated) return b.latestCreated - a.latestCreated;
      return a.id.localeCompare(b.id);
    });
    return list;
  }, [allMessages, draftThreadIds, t]);

  const rawSelectedThread =
    controlledThreadId !== undefined ? controlledThreadId : localActiveThreadId;
  const effectiveThreadId = useMemo(() => {
    if (rawSelectedThread) {
      const norm = normalizeSupervisorThreadId(rawSelectedThread);
      if (threads.some((th) => th.id === norm)) {
        return norm;
      }
    }
    return threads[0]?.id ?? DEFAULT_SUPERVISOR_THREAD_ID;
  }, [rawSelectedThread, threads]);

  const activeThread = useMemo(
    () => threads.find((th) => th.id === effectiveThreadId) ?? threads[0],
    [effectiveThreadId, threads],
  );
  const messages = activeThread?.messages ?? [];

  const messagesCount = messages.length;
  const isBusy = Boolean(run?.supervisor?.busy);

  useEffect(() => {
    if (messagesCount > 0 || isBusy) {
      threadEndRef.current?.scrollIntoView?.({ block: 'end' });
    }
  }, [effectiveThreadId, messagesCount, isBusy]);

  const combinedFocusNonce = autoFocusNonce + localFocusNonce;
  useEffect(() => {
    if (combinedFocusNonce > 0) {
      textareaRef.current?.focus();
    }
  }, [combinedFocusNonce]);

  if (!run) {
    return (
      <div className="flex flex-1 items-center justify-center p-8 text-[12.5px] text-ink-muted">
        {t('workbench.noRunSelected')}
      </div>
    );
  }

  const runStatus = run.status || run.state || 'unknown';
  const chatClosed = runStatus === 'cancelled' || runStatus === 'abandoned';
  const busy = Boolean(run.supervisor?.busy);
  const canChat = Boolean(capabilities.chat_supervisor) && !chatClosed && !busy && !sending;
  const threadHasPending = messages.some((m) => m.state === 'queued' || m.state === 'running');
  const anyMsgPending = allMessages.some((m) => m.state === 'queued' || m.state === 'running');
  const threadBusy = busy && (threadHasPending || !anyMsgPending);
  const inSession = messages.length > 0 || threadBusy || sending;
  const projectLabel = run.project_name || run.mod_id || run.id;
  const srcVer = run.request?.source_minecraft || '';
  const tgtVer = run.request?.target_minecraft || '';
  const versionRoute = srcVer || tgtVer ? `${srcVer || '?'} → ${tgtVer || '?'}` : '';
  const branch = run.workspace?.branch || run.workspace_branch || '';
  const usedTokens = run.budget?.used_tokens;
  const supervisorModel =
    (capabilities.configure_roles ? resolveSupervisorModelFromPolicy(globalModelConfig) : null) ||
    resolveSupervisorModelFromPolicy(run.model_policy);

  const hasSubmittableContent = Boolean(draftText.trim() || attachedImages.length > 0);
  const isCenteredLanding = !inSession && Boolean(capabilities.chat_supervisor) && !chatClosed;
  const showContextStrip = !inSession && Boolean(capabilities.chat_supervisor) && !chatClosed;

  const statusTone =
    runStatus === 'failed' || runStatus === 'blocked' || runStatus === 'interrupted'
      ? 'oxide'
      : runStatus === 'running' || runStatus === 'succeeded'
        ? 'patina'
        : 'neutral';

  function handleSelectThread(tid: string) {
    if (onSelectThread) {
      onSelectThread(tid);
    } else {
      setLocalActiveThreadId(tid);
    }
    setMobileRailOpen(false);
  }

  function handleStartNewThread() {
    if (onNewThread) {
      onNewThread();
      setMobileRailOpen(false);
      return;
    }
    const existingBlank = threads.find((th) => th.messages.length === 0);
    if (existingBlank) {
      setLocalActiveThreadId(existingBlank.id);
    } else {
      const nextId = createSupervisorThreadId();
      setLocalDraftThreadIds((prev) => [...prev, nextId]);
      setLocalActiveThreadId(nextId);
    }
    setLocalFocusNonce((n) => n + 1);
    setMobileRailOpen(false);
  }

  function reportImageIssue(message: string) {
    setImageError(message);
    onNotify?.('warning', message);
  }

  async function addImageFiles(rawFiles: FileList | File[]) {
    if (chatClosed) return;
    const files = Array.from(rawFiles);
    if (files.length === 0) return;
    setImageError(null);

    const next = [...attachedImages];
    let totalBytes = next.reduce((acc, item) => acc + item.size_bytes, 0);
    let lastError: string | null = null;

    for (const file of files) {
      if (next.length >= MAX_CHAT_IMAGES) {
        lastError = t('supervisor.imageMaxCount', { max: MAX_CHAT_IMAGES });
        break;
      }
      const mime = normalizeImageMime(file);
      if (!mime) {
        lastError = t('supervisor.imageUnsupportedType');
        continue;
      }
      if (file.size <= 0 || file.size > MAX_CHAT_IMAGE_BYTES) {
        lastError = t('supervisor.imageTooLarge', { name: file.name || 'image' });
        continue;
      }
      if (totalBytes + file.size > MAX_CHAT_TOTAL_IMAGE_BYTES) {
        lastError = t('supervisor.imageTotalTooLarge');
        continue;
      }
      try {
        const dataUrl = await readFileAsDataUrl(file);
        const commaIdx = dataUrl.indexOf(',');
        const dataBase64 = commaIdx >= 0 ? dataUrl.slice(commaIdx + 1) : dataUrl;
        if (!dataBase64) {
          lastError = t('supervisor.imageReadFailed', { name: file.name || 'image' });
          continue;
        }
        const fallbackExt = mime === 'image/jpeg' ? 'jpg' : mime.split('/')[1] || 'png';
        next.push({
          id:
            typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
              ? crypto.randomUUID()
              : `img-${Date.now()}-${Math.random().toString(16).slice(2)}`,
          name: file.name || `pasted-image.${fallbackExt}`,
          mime_type: mime,
          size_bytes: file.size,
          data_base64: dataBase64,
          preview_url: dataUrl,
        });
        totalBytes += file.size;
      } catch {
        lastError = t('supervisor.imageReadFailed', { name: file.name || 'image' });
      }
    }

    if (next.length !== attachedImages.length) {
      setAttachedImages(next);
    }
    if (lastError) {
      reportImageIssue(lastError);
    }
  }

  function handleRemovePendingImage(imgId: string) {
    setImageError(null);
    setAttachedImages(attachedImages.filter((item) => item.id !== imgId));
  }

  function handleFileInputChange(ev: React.ChangeEvent<HTMLInputElement>) {
    if (ev.target.files && ev.target.files.length > 0) {
      void addImageFiles(ev.target.files);
    }
    ev.target.value = '';
  }

  function handlePaste(ev: React.ClipboardEvent<HTMLTextAreaElement>) {
    if (chatClosed) return;
    const clipboardFiles: File[] = [];
    const items = ev.clipboardData?.items;
    if (items) {
      for (const item of Array.from(items)) {
        if (item.kind === 'file' && item.type.startsWith('image/')) {
          const f = item.getAsFile();
          if (f) clipboardFiles.push(f);
        }
      }
    }
    if (clipboardFiles.length === 0 && ev.clipboardData?.files?.length) {
      for (const f of Array.from(ev.clipboardData.files)) {
        if (f.type.startsWith('image/')) {
          clipboardFiles.push(f);
        }
      }
    }
    if (clipboardFiles.length > 0) {
      const pastedText = ev.clipboardData?.getData('text/plain') || '';
      if (!pastedText) {
        ev.preventDefault();
      }
      void addImageFiles(clipboardFiles);
    }
  }

  function handleComposerDragOver(ev: React.DragEvent<HTMLDivElement>) {
    if (chatClosed) return;
    if (ev.dataTransfer?.types?.includes('Files')) {
      ev.preventDefault();
      if (!dragActive) setDragActive(true);
    }
  }

  function handleComposerDragLeave(ev: React.DragEvent<HTMLDivElement>) {
    if (!ev.currentTarget.contains(ev.relatedTarget as Node | null)) {
      setDragActive(false);
    }
  }

  function handleComposerDrop(ev: React.DragEvent<HTMLDivElement>) {
    setDragActive(false);
    if (chatClosed) return;
    const files = ev.dataTransfer?.files;
    if (files && files.length > 0) {
      ev.preventDefault();
      void addImageFiles(files);
    }
  }

  async function submitMessage() {
    if (!canChat || !hasSubmittableContent) return;
    const prefix = attachedTask
      ? `[Node: ${attachedTask.label} (${attachedTask.id})]\n`
      : '';
    const trimmed = draftText.trim();
    const textPayload = trimmed ? prefix + trimmed : prefix.trim();
    const imagesToSend = attachedImages;
    const result =
      effectiveThreadId !== DEFAULT_SUPERVISOR_THREAD_ID
        ? await onSend(
            textPayload,
            imagesToSend.length > 0 ? imagesToSend : undefined,
            effectiveThreadId,
          )
        : imagesToSend.length > 0
          ? await onSend(textPayload, imagesToSend)
          : await onSend(textPayload);
    if (result !== false) {
      onChangeDraftText('');
      onChangeAttachedNodeId(null);
      setAttachedImages([]);
      setImageError(null);
    }
  }

  function handleKeyDown(ev: React.KeyboardEvent<HTMLTextAreaElement>) {
    if ((ev.metaKey || ev.ctrlKey) && ev.key === 'Enter') {
      ev.preventDefault();
      void submitMessage();
    }
  }

  function handleToggleNodeCitation(taskId: string) {
    if (!capabilities.chat_supervisor || chatClosed) {
      onLocateNode(taskId);
      setMobileRailOpen(false);
      return;
    }
    onChangeAttachedNodeId(attachedNodeId === taskId ? null : taskId);
    setMobileRailOpen(false);
    textareaRef.current?.focus();
  }

  function handleToggleContextRail() {
    const isDesktop =
      typeof window !== 'undefined' && typeof window.matchMedia === 'function'
        ? window.matchMedia('(min-width: 1024px)').matches
        : true;
    if (isDesktop) {
      setDesktopRailOpen((v) => !v);
    } else {
      setMobileRailOpen((v) => !v);
    }
  }

  async function handleCopyMessage(msgId: string, text: string) {
    try {
      await navigator.clipboard?.writeText(text);
      setCopiedMsgId(msgId);
      window.setTimeout(() => {
        setCopiedMsgId((prev) => (prev === msgId ? null : prev));
      }, 1800);
    } catch {
      // Ignore clipboard permission errors in restricted contexts
    }
  }

  const composerNode = (
    <div
      onDragOver={handleComposerDragOver}
      onDragLeave={handleComposerDragLeave}
      onDrop={handleComposerDrop}
      data-drag-active={dragActive ? 'true' : 'false'}
      className={cn(
        'foundry-composer relative rounded-[10px] border bg-bench flex flex-col transition-colors',
        dragActive
          ? 'border-patina ring-1 ring-patina/60 bg-patina-tint/30'
          : 'border-rule-strong/75',
      )}
    >
      <input
        ref={fileInputRef}
        type="file"
        accept="image/png,image/jpeg,image/webp,image/gif"
        multiple
        data-testid="supervisor-image-input"
        aria-label={t('supervisor.attachImage')}
        onChange={handleFileInputChange}
        className="hidden"
      />

      {dragActive && (
        <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center rounded-[9px] bg-canvas/80 backdrop-blur-[1px]">
          <span className="inline-flex items-center gap-2 rounded-[6px] border border-patina-rule bg-patina-tint px-3 py-1.5 text-[12.5px] font-medium text-patina">
            <ImagePlus className="h-4 w-4 shrink-0" />
            {t('supervisor.dropImagesHere')}
          </span>
        </div>
      )}

      {(attachedTask || attachedImages.length > 0 || imageError) && (
        <div className="flex flex-col gap-2 px-3.5 pt-2.5 pb-0">
          {attachedTask && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="inline-flex items-center gap-1.5 rounded-[4px] border border-patina-rule bg-patina-tint px-2 py-0.5 text-[11.5px] text-patina max-w-full">
                <span className={cn('h-1.5 w-1.5 rounded-full shrink-0', dotToneClass(attachedTask.state))} />
                <span className="truncate max-w-[260px] font-medium">{attachedTask.label}</span>
                <span className="font-mono text-[10.5px] opacity-80 shrink-0">{attachedTask.stageId}</span>
                <button
                  type="button"
                  aria-label={t('supervisor.removeAttachment')}
                  onClick={() => onChangeAttachedNodeId(null)}
                  className="ml-0.5 inline-flex h-4 w-4 items-center justify-center rounded-[3px] hover:bg-patina/15 hover:text-ink-primary shrink-0"
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            </div>
          )}

          {attachedImages.length > 0 && (
            <div
              data-testid="supervisor-pending-images"
              className="flex flex-wrap items-center gap-2"
            >
              {attachedImages.map((img) => (
                <div
                  key={img.id}
                  className="group relative h-16 w-16 shrink-0 overflow-hidden rounded-[6px] border border-rule bg-canvas"
                  title={img.name}
                >
                  <img
                    src={img.preview_url}
                    alt={img.name}
                    className="h-full w-full object-cover"
                  />
                  <button
                    type="button"
                    aria-label={t('supervisor.removeImage', { name: img.name })}
                    onClick={() => handleRemovePendingImage(img.id)}
                    className="absolute right-1 top-1 inline-flex h-4 w-4 items-center justify-center rounded-full bg-black/75 text-white hover:bg-oxide transition-colors"
                  >
                    <X className="h-2.5 w-2.5" />
                  </button>
                  <span className="pointer-events-none absolute inset-x-0 bottom-0 truncate bg-black/65 px-1 text-[9.5px] text-white/90">
                    {img.name}
                  </span>
                </div>
              ))}
            </div>
          )}

          {imageError && (
            <div
              role="status"
              className="flex items-center justify-between gap-2 rounded-[5px] border border-oxide-rule bg-oxide-tint/80 px-2.5 py-1 text-[11.5px] text-oxide-text"
            >
              <span className="inline-flex items-center gap-1.5 min-w-0">
                <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                <span className="truncate">{imageError}</span>
              </span>
              <button
                type="button"
                aria-label={t('app.close')}
                onClick={() => setImageError(null)}
                className="inline-flex h-4 w-4 items-center justify-center rounded-[3px] hover:bg-oxide/20 shrink-0"
              >
                <X className="h-3 w-3" />
              </button>
            </div>
          )}
        </div>
      )}

      <textarea
        ref={textareaRef}
        rows={isCenteredLanding ? 3 : 1}
        value={draftText}
        onChange={(e) => onChangeDraftText(e.target.value)}
        onKeyDown={handleKeyDown}
        onPaste={handlePaste}
        disabled={chatClosed}
        placeholder={t('supervisor.placeholder')}
        className={cn(
          'w-full resize-none border-0 bg-transparent px-3.5 pt-3 pb-1.5 text-[13.5px] leading-[1.6] text-ink-primary placeholder:text-ink-muted focus:outline-none disabled:opacity-50 overflow-y-auto max-h-[220px]',
          isCenteredLanding ? 'min-h-[88px]' : 'min-h-[48px]',
        )}
      />

      <div className="flex items-center justify-between gap-2 px-2.5 pb-2.5 pt-1">
        <div ref={pickerContainerRef} className="relative flex items-center gap-1.5 min-w-0">
          <button
            type="button"
            aria-expanded={pickerOpen}
            aria-haspopup="listbox"
            disabled={chatClosed}
            onClick={() => setPickerOpen((v) => !v)}
            className={cn(
              'foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[5px] border px-2 text-[11.5px] font-medium disabled:opacity-45',
              pickerOpen || attachedTask
                ? 'border-patina-rule bg-patina-tint text-patina'
                : 'border-rule bg-canvas/80 text-ink-secondary hover:border-rule-strong hover:text-ink-primary',
            )}
          >
            <Plus className="h-3 w-3 shrink-0" />
            <span>{t('supervisor.attachNode')}</span>
          </button>

          <button
            type="button"
            disabled={chatClosed || attachedImages.length >= MAX_CHAT_IMAGES}
            title={
              attachedImages.length >= MAX_CHAT_IMAGES
                ? t('supervisor.imageMaxCount', { max: MAX_CHAT_IMAGES })
                : t('supervisor.attachImageHint')
            }
            onClick={() => fileInputRef.current?.click()}
            className={cn(
              'foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[5px] border px-2 text-[11.5px] font-medium disabled:opacity-45',
              attachedImages.length > 0
                ? 'border-patina-rule bg-patina-tint text-patina'
                : 'border-rule bg-canvas/80 text-ink-secondary hover:border-rule-strong hover:text-ink-primary',
            )}
          >
            <ImagePlus className="h-3.5 w-3.5 shrink-0" />
            <span>
              {attachedImages.length > 0
                ? t('supervisor.attachImageCount', { count: attachedImages.length })
                : t('supervisor.attachImage')}
            </span>
          </button>

          <div
            role="listbox"
            aria-hidden={!pickerOpen}
            data-open={pickerOpen ? 'true' : 'false'}
            className="foundry-popover-up absolute left-0 bottom-full mb-2 z-20 w-72 max-h-56 overflow-y-auto rounded-[6px] border border-rule-strong bg-bench p-1 shadow-xl"
          >
            {sortedTasks.length === 0 ? (
              <div className="p-2 text-[11.5px] text-ink-muted">
                {t('supervisor.noNodesToAttach')}
              </div>
            ) : (
              sortedTasks.map((tk) => (
                <button
                  key={tk.id}
                  type="button"
                  role="option"
                  aria-selected={attachedNodeId === tk.id}
                  tabIndex={pickerOpen ? 0 : -1}
                  onClick={() => {
                    onChangeAttachedNodeId(tk.id);
                    setPickerOpen(false);
                    textareaRef.current?.focus();
                  }}
                  className="foundry-popover-item flex w-full items-center justify-between gap-2 rounded-[4px] px-2.5 py-1.5 text-left text-[12px] text-ink-primary"
                >
                  <span className="inline-flex items-center gap-2 min-w-0">
                    <span className={cn('h-1.5 w-1.5 rounded-full shrink-0', dotToneClass(tk.state))} />
                    <span className="truncate">{tk.label}</span>
                  </span>
                  <span className="font-mono text-[10.5px] text-ink-muted shrink-0">
                    {tk.stageId}
                  </span>
                </button>
              ))
            )}
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <span className="hidden sm:inline font-mono text-[10.5px] text-ink-muted">
            {t('supervisor.shortcutHint')}
          </span>
          <Button
            size="sm"
            variant="primary"
            disabled={!canChat || !hasSubmittableContent}
            onClick={() => void submitMessage()}
            className="rounded-[6px] px-3"
          >
            <Send className="h-3 w-3" />
            {sending ? t('supervisor.sending') : t('supervisor.send')}
          </Button>
        </div>
      </div>
    </div>
  );

  const contextRailContent = (
    <>
      <div className="flex items-center justify-between gap-2 border-b border-rule px-4 py-3 shrink-0">
        <div className="flex items-center gap-2 min-w-0">
          <h2 className="text-[12px] font-semibold text-ink-primary truncate">
            {t('supervisor.contextTitle')}
          </h2>
          <StatusPill tone={capabilities.chat_supervisor ? 'patina' : 'brass'}>
            {capabilities.chat_supervisor
              ? t('supervisor.contextModeReadonly')
              : t('supervisor.contextModeRemote')}
          </StatusPill>
        </div>
        <button
          type="button"
          aria-label={t('app.close')}
          onClick={() => setMobileRailOpen(false)}
          className="foundry-btn inline-flex lg:hidden h-6 w-6 items-center justify-center rounded-[4px] text-ink-muted hover:bg-hover hover:text-ink-primary"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      <div className="flex-1 overflow-y-auto px-4 py-3.5 flex flex-col gap-5 min-h-0">
        {/* INSTANCE METADATA */}
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1.5 text-[11.5px]">
          {versionRoute && (
            <>
              <dt className="text-ink-muted">{t('supervisor.metaRoute')}</dt>
              <dd className="font-mono text-right text-ink-primary truncate" title={versionRoute}>
                {versionRoute}
              </dd>
            </>
          )}
          {branch && (
            <>
              <dt className="text-ink-muted">{t('supervisor.metaBranch')}</dt>
              <dd className="font-mono text-right text-ink-primary truncate" title={branch}>
                {branch}
              </dd>
            </>
          )}
          <dt className="text-ink-muted">{t('supervisor.metaModel')}</dt>
          <dd
            className="font-mono text-right text-ink-primary truncate"
            title={supervisorModel || t('supervisor.metaModelDefault')}
          >
            {supervisorModel || t('supervisor.metaModelDefault')}
          </dd>
          {run.elapsed_seconds != null && (
            <>
              <dt className="text-ink-muted">{t('supervisor.metaElapsed')}</dt>
              <dd className="font-mono text-right text-ink-secondary tabular-nums">
                {formatDuration(run.elapsed_seconds)}
              </dd>
            </>
          )}
          {usedTokens != null && (
            <>
              <dt className="text-ink-muted">{t('supervisor.metaTokens')}</dt>
              <dd className="font-mono text-right text-ink-secondary tabular-nums">
                {formatTokens(usedTokens)} tok
              </dd>
            </>
          )}
        </dl>

        {/* CONVERSATIONS (MULTI-THREAD SWITCHER) */}
        {threads.length > 1 && (
          <section className="border-t border-rule pt-4 flex flex-col gap-2">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-[11.5px] font-semibold text-ink-secondary">
                {t('supervisor.conversationsHeading')}
              </h3>
              <div className="flex items-center gap-1.5">
                <span className="font-mono text-[11px] text-ink-muted tabular-nums">
                  {threads.length}
                </span>
                {capabilities.chat_supervisor && !chatClosed && (
                  <button
                    type="button"
                    aria-label={t('supervisor.newConversation')}
                    title={t('supervisor.newConversation')}
                    onClick={handleStartNewThread}
                    className="foundry-btn inline-flex h-5 w-5 items-center justify-center rounded-[4px] border border-rule bg-bench text-ink-secondary hover:border-patina-rule hover:text-patina"
                  >
                    <Plus className="h-3 w-3" />
                  </button>
                )}
              </div>
            </div>
            <div className="flex flex-col gap-1">
              {threads.map((th) => {
                const isCurrent = th.id === effectiveThreadId;
                return (
                  <button
                    key={th.id}
                    type="button"
                    data-thread-id={th.id}
                    aria-current={isCurrent ? 'true' : undefined}
                    onClick={() => handleSelectThread(th.id)}
                    className={cn(
                      'foundry-context-row flex w-full items-center justify-between gap-2 rounded-[5px] border px-2.5 py-1.5 text-left text-[12px]',
                      isCurrent
                        ? 'border-patina-rule bg-patina-tint text-patina'
                        : 'border-transparent bg-transparent text-ink-secondary',
                    )}
                  >
                    <span className="inline-flex items-center gap-2 min-w-0">
                      <MessageSquare className="h-3 w-3 shrink-0 opacity-75" />
                      <span className="truncate font-medium">{th.title}</span>
                    </span>
                    <span className="font-mono text-[10.5px] text-ink-muted tabular-nums shrink-0">
                      {th.turnCount > 0 ? th.turnCount : t('supervisor.newConversationBadge')}
                    </span>
                  </button>
                );
              })}
            </div>
          </section>
        )}

        {/* WORKBENCH NODES OR PIPELINE */}
        <section className="border-t border-rule pt-4 flex flex-col gap-2">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-[11.5px] font-semibold text-ink-secondary">
              {sortedTasks.length > 0
                ? t('supervisor.nodesHeading')
                : t('supervisor.pipelineHeading')}
            </h3>
            <span className="font-mono text-[11px] text-ink-muted tabular-nums">
              {sortedTasks.length > 0 ? sortedTasks.length : RAIL_PHASES.length}
            </span>
          </div>

          {sortedTasks.length > 0 ? (
            <div className="flex flex-col gap-1">
              {sortedTasks.map((tk) => {
                const isAttached = attachedNodeId === tk.id;
                const fault = isFaultState(tk.state);
                return (
                  <button
                    key={tk.id}
                    type="button"
                    data-active={isAttached ? 'true' : 'false'}
                    aria-pressed={capabilities.chat_supervisor && !chatClosed ? isAttached : undefined}
                    onClick={() => handleToggleNodeCitation(tk.id)}
                    className={cn(
                      'foundry-context-row flex w-full items-center justify-between gap-2 rounded-[5px] border px-2.5 py-1.5 text-left text-[12px]',
                      isAttached
                        ? 'border-patina-rule bg-patina-tint text-patina'
                        : fault
                          ? 'border-oxide-rule/70 bg-oxide-tint/60 text-ink-primary'
                          : 'border-transparent bg-transparent text-ink-secondary',
                    )}
                  >
                    <span className="inline-flex items-center gap-2 min-w-0">
                      <span className={cn('h-1.5 w-1.5 rounded-full shrink-0', dotToneClass(tk.state))} />
                      <span className="truncate font-medium">{tk.label}</span>
                    </span>
                    {isAttached ? (
                      <span className="inline-flex items-center gap-1 text-[10.5px] font-medium text-patina shrink-0">
                        <Check className="h-3 w-3" />
                        {t('supervisor.nodeAttachedBadge')}
                      </span>
                    ) : (
                      <span className="font-mono text-[10.5px] text-ink-muted shrink-0">
                        {tk.stageId}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          ) : (
            <div className="flex flex-col gap-1">
              {RAIL_PHASES.map((phase) => {
                const st = phaseStates[phase];
                return (
                  <div
                    key={phase}
                    className="flex items-center justify-between gap-2 rounded-[4px] px-2 py-1 text-[12px]"
                  >
                    <span className="inline-flex items-center gap-2 min-w-0">
                      <span className={cn('h-1.5 w-1.5 rounded-full shrink-0', dotToneClass(st))} />
                      <span
                        className={cn(
                          'truncate',
                          st === 'running' || isFaultState(st)
                            ? 'text-ink-primary font-medium'
                            : 'text-ink-secondary',
                        )}
                      >
                        {t(`stages.${phase}`)}
                      </span>
                    </span>
                    <span className="text-[11px] text-ink-muted shrink-0">
                      {t(`status.${st}`, { defaultValue: st })}
                    </span>
                  </div>
                );
              })}
            </div>
          )}
        </section>

        {/* DIAGNOSTIC REPORTS */}
        <section className="border-t border-rule pt-4 flex flex-col gap-2">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-[11.5px] font-semibold text-ink-secondary">
              {t('supervisor.reportsHeading')}
            </h3>
            <span className="font-mono text-[11px] text-ink-muted tabular-nums">
              {reportEntries.length}
            </span>
          </div>

          {reportEntries.length === 0 ? (
            <div className="text-[11.5px] text-ink-muted">—</div>
          ) : (
            <div className="flex flex-col gap-1">
              {reportEntries.map((entry) => (
                <button
                  key={entry.key}
                  type="button"
                  disabled={!capabilities.view_artifacts}
                  aria-label={t('supervisor.openReportAria', { name: entry.label })}
                  onClick={() => onOpenArtifact(entry.artifactName)}
                  className="foundry-context-row flex w-full items-center gap-2 rounded-[5px] border border-transparent px-2.5 py-1.5 text-left font-mono text-[11.5px] text-ink-secondary hover:text-ink-primary disabled:opacity-50"
                >
                  <FileText className="h-3.5 w-3.5 text-ink-muted shrink-0" />
                  <span className="truncate min-w-0">{entry.label}</span>
                </button>
              ))}
            </div>
          )}
        </section>
      </div>
    </>
  );

  return (
    <div className="flex flex-1 flex-col min-w-0 min-h-0 overflow-hidden bg-canvas">
      {/* HEADER */}
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-rule bg-canvas px-5 py-2.5 min-h-[52px] shrink-0">
        <div className="flex flex-wrap items-center gap-2.5 min-w-0">
          <h1 className="text-[15.5px] font-semibold tracking-[-0.015em] text-ink-primary">
            {t('supervisor.title')}
          </h1>
          <span
            title={versionRoute ? `${projectLabel} · ${versionRoute}` : projectLabel}
            className="rounded-[4px] border border-rule bg-bench px-2 py-0.5 font-mono text-[11px] text-ink-secondary truncate max-w-[260px]"
          >
            {projectLabel}
            {versionRoute ? ` · ${versionRoute}` : ''}
          </span>
          <StatusPill tone={statusTone} dot pulse={runStatus === 'running'}>
            {t(`status.${runStatus}`, { defaultValue: runStatus })}
          </StatusPill>
        </div>

        <div className="flex items-center gap-2.5">
          <span className="hidden sm:inline-flex items-center gap-1.5 text-[12px] text-ink-muted">
            {!capabilities.chat_supervisor ? (
              <Eye className="h-3.5 w-3.5 text-brass shrink-0" />
            ) : (
              <span
                className={cn(
                  'h-1.5 w-1.5 rounded-full shrink-0',
                  chatClosed ? 'bg-ink-muted' : 'bg-patina',
                  busy && 'status-dot-running',
                )}
              />
            )}
            <span>
              {!capabilities.chat_supervisor
                ? t('supervisor.readonlyStatus')
                : chatClosed
                  ? t('supervisor.ended')
                  : busy
                    ? t('supervisor.busy')
                    : t('supervisor.canSend')}
            </span>
          </span>

          {capabilities.chat_supervisor && !chatClosed && (
            <Button
              size="sm"
              onClick={handleStartNewThread}
              title={t('supervisor.newConversation')}
            >
              <MessageSquarePlus className="h-3.5 w-3.5 shrink-0" />
              <span>{t('supervisor.newConversation')}</span>
            </Button>
          )}

          <button
            type="button"
            aria-label={t('supervisor.toggleContext')}
            aria-pressed={desktopRailOpen || mobileRailOpen}
            title={t('supervisor.toggleContext')}
            onClick={handleToggleContextRail}
            className={cn(
              'foundry-btn inline-flex h-7 items-center gap-1.5 rounded-[4px] border px-2 text-[12px] font-medium',
              desktopRailOpen
                ? 'lg:border-patina-rule lg:bg-patina-tint lg:text-patina border-rule bg-bench text-ink-secondary hover:border-rule-strong hover:text-ink-primary'
                : 'border-rule bg-bench text-ink-secondary hover:border-rule-strong hover:text-ink-primary',
              mobileRailOpen && 'border-patina-rule bg-patina-tint text-patina',
            )}
          >
            <PanelRight className="h-3.5 w-3.5 shrink-0" />
            <span className="hidden xl:inline">{t('supervisor.contextButton')}</span>
          </button>

          <Button size="sm" onClick={onBackToWorkbench}>
            <ArrowLeft className="h-3.5 w-3.5" />
            {t('supervisor.backToWorkbench')}
          </Button>
        </div>
      </header>

      {/* SUBTLE PRE-SESSION NOTICE BAR (disappears immediately once conversation starts) */}
      {showContextStrip && (
        <div
          data-testid="supervisor-context-strip"
          className="border-b border-rule bg-rail/70 px-5 py-1.5 text-center text-[11.5px] text-ink-muted shrink-0"
        >
          {runStatus === 'succeeded'
            ? t('supervisor.postDeliveryContextBanner')
            : t('supervisor.contextBanner')}
        </div>
      )}

      {!capabilities.chat_supervisor && (
        <div className="flex items-center justify-center gap-2 border-b border-brass-rule bg-brass-tint/70 px-5 py-1.5 text-[11.5px] text-brass shrink-0">
          <Eye className="h-3.5 w-3.5 shrink-0" />
          <span>{t('supervisor.readonlyBanner')}</span>
        </div>
      )}

      {/* WORKSPACE BODY: CONVERSATION STAGE + DOCKED CONTEXT RAIL */}
      <div className="relative flex flex-1 min-w-0 min-h-0 overflow-hidden">
        {/* LEFT CONVERSATION STAGE */}
        <div className="flex flex-1 flex-col min-w-0 min-h-0 overflow-hidden">
          {isCenteredLanding ? (
            <div
              data-layout="centered-landing"
              className="flex-1 overflow-y-auto min-h-0 px-5 sm:px-8 py-6 flex flex-col"
            >
              <div className="my-auto mx-auto w-full max-w-[740px] pb-8">
                {composerNode}
              </div>
            </div>
          ) : (
            <>
              <div
                data-layout="active-thread"
                className="flex-1 overflow-y-auto min-h-0 px-5 sm:px-8 pt-6 pb-8"
              >
                <div className="mx-auto flex w-full max-w-[760px] min-h-full flex-col gap-5">
                  {messages.length === 0 && !threadBusy ? (
                    <div className="my-auto flex flex-col items-center justify-center gap-3 py-10 text-center">
                      <p className="text-[13px] text-ink-muted">
                        {capabilities.chat_supervisor
                          ? t('supervisor.empty')
                          : t('supervisor.emptyReadonly')}
                      </p>
                      <Button size="sm" onClick={onBackToWorkbench}>
                        <ArrowLeft className="h-3.5 w-3.5" />
                        {t('supervisor.backToWorkbench')}
                      </Button>
                    </div>
                  ) : (
                    messages.map((msg, msgIndex) => {
                      const isUser = msg.role === 'user';
                      const previousUserMsg =
                        !isUser && msgIndex > 0 && messages[msgIndex - 1]?.role === 'user'
                          ? messages[msgIndex - 1]
                          : null;

                      if (isUser) {
                        const parsed = parseUserMessageCitation(msg.content);
                        const attachments = msg.attachments ?? [];
                        return (
                          <article
                            key={msg.id}
                            className="rounded-[8px] border border-rule bg-bench px-4 py-3 flex flex-col gap-2"
                          >
                            <div className="flex items-center justify-between gap-2 text-[11.5px]">
                              <span className="font-semibold text-ink-primary">
                                {t('supervisor.you')}
                              </span>
                              <span className="font-mono text-ink-muted tabular-nums">
                                {formatClock(msg.created)}
                              </span>
                            </div>
                            {parsed.citedNode && (
                              <div>
                                <span className="inline-flex items-center gap-1.5 rounded-[4px] border border-patina-rule bg-patina-tint px-2 py-0.5 font-mono text-[11px] text-patina">
                                  {parsed.citedNode}
                                </span>
                              </div>
                            )}
                            {attachments.length > 0 && (
                              <div className="flex flex-wrap items-center gap-2 pt-0.5">
                                {attachments.map((att) => (
                                  <ChatAttachmentThumb
                                    key={att.id}
                                    runId={run.id}
                                    attachment={att}
                                    onInspect={(src, name) => setPreviewLightbox({ src, name })}
                                  />
                                ))}
                              </div>
                            )}
                            {parsed.body && (
                              <p className="whitespace-pre-wrap break-words text-[13.5px] leading-[1.65] text-ink-primary">
                                {parsed.body}
                              </p>
                            )}
                          </article>
                        );
                      }

                      if (isMultimodalUnsupportedMessage(msg, previousUserMsg)) {
                        const failedModel = msg.error_model || supervisorModel;
                        return (
                          <article
                            key={msg.id}
                            role="alert"
                            data-testid="supervisor-multimodal-alert"
                            className="foundry-alert-bubble-in rounded-[10px] border-2 border-banner-error-border bg-banner-error-bg px-4 py-3.5 text-banner-error-ink shadow-[0_6px_24px_rgba(201,92,87,0.2)] flex flex-col gap-2.5"
                          >
                            <div className="flex items-start justify-between gap-3">
                              <div className="flex items-center gap-2 min-w-0">
                                <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-banner-error-accent/20 text-banner-error-accent">
                                  <AlertTriangle className="h-3.5 w-3.5" />
                                </span>
                                <span className="text-[13.5px] font-semibold tracking-[-0.01em] text-banner-error-ink">
                                  {t('supervisor.multimodalAlertTitle')}
                                </span>
                              </div>
                              <span className="font-mono text-[11px] opacity-80 tabular-nums shrink-0">
                                {formatClock(msg.created)}
                              </span>
                            </div>

                            <p className="text-[13px] leading-[1.65] text-banner-error-ink/95">
                              {failedModel
                                ? t('supervisor.multimodalAlertBodyWithModel', { model: failedModel })
                                : t('supervisor.multimodalAlertBody')}
                            </p>

                            <div className="flex flex-wrap items-center justify-between gap-2.5 pt-0.5">
                              {capabilities.configure_roles && onOpenModelSettings && (
                                <button
                                  type="button"
                                  onClick={onOpenModelSettings}
                                  className="foundry-btn inline-flex h-8 items-center gap-1.5 rounded-[6px] border border-banner-error-accent/70 bg-banner-error-accent/20 px-3 text-[12px] font-semibold text-banner-error-ink hover:bg-banner-error-accent/30"
                                >
                                  <Settings className="h-3.5 w-3.5 shrink-0" />
                                  <span>{t('supervisor.multimodalAlertAction')}</span>
                                </button>
                              )}
                              {msg.content && (
                                <details className="text-[11.5px] text-banner-error-ink/80 max-w-full">
                                  <summary className="cursor-pointer select-none hover:text-banner-error-ink">
                                    {t('supervisor.multimodalAlertDetails')}
                                  </summary>
                                  <pre className="mt-2 max-h-36 overflow-auto whitespace-pre-wrap break-words rounded-[5px] border border-banner-error-border/60 bg-black/20 p-2 font-mono text-[11px] text-banner-error-ink/90">
                                    {msg.content}
                                  </pre>
                                </details>
                              )}
                            </div>
                          </article>
                        );
                      }

                      if (msg.state === 'failed') {
                        return (
                          <article
                            key={msg.id}
                            role="alert"
                            data-testid="supervisor-error-bubble"
                            className="foundry-alert-bubble-in rounded-[8px] border border-oxide-rule bg-oxide-tint/85 px-4 py-3 flex flex-col gap-2"
                          >
                            <div className="flex items-center justify-between gap-2 text-[11.5px]">
                              <span className="inline-flex items-center gap-2 font-semibold text-oxide-text">
                                <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                                {t('supervisor.failedBubbleTitle')}
                              </span>
                              <span className="font-mono text-oxide-text/80 tabular-nums">
                                {formatClock(msg.created)}
                              </span>
                            </div>
                            <p className="whitespace-pre-wrap break-words text-[13px] leading-[1.65] text-ink-primary">
                              {msg.content}
                            </p>
                          </article>
                        );
                      }

                      const mentionedArtifact = extractReferencedArtifact(msg.content);
                      const mentionedTask =
                        tasks.find(
                          (tk) =>
                            msg.content.includes(tk.id) ||
                            (tk.label && msg.content.includes(tk.label.split(' ')[0])),
                        ) ??
                        tasks.find((tk) => tk.state === 'failed' || tk.state === 'blocked') ??
                        null;

                      const isCopied = copiedMsgId === msg.id;

                      return (
                        <article
                          key={msg.id}
                          className="border-l-2 border-patina pl-4 py-0.5 flex flex-col gap-3"
                        >
                          <div className="flex items-center justify-between gap-2 text-[11.5px]">
                            <span className="inline-flex items-center gap-2 font-semibold text-ink-primary">
                              <span className="h-1.5 w-1.5 rounded-full bg-patina" />
                              {t('supervisor.assistant')}
                            </span>
                            <div className="flex items-center gap-2">
                              <button
                                type="button"
                                aria-label={t('supervisor.copyMessage')}
                                title={isCopied ? t('app.copied') : t('supervisor.copyMessage')}
                                onClick={() => void handleCopyMessage(msg.id, msg.content)}
                                className="foundry-btn inline-flex h-6 w-6 items-center justify-center rounded-[4px] text-ink-muted hover:bg-hover hover:text-ink-primary"
                              >
                                {isCopied ? (
                                  <Check className="h-3 w-3 text-patina" />
                                ) : (
                                  <Copy className="h-3 w-3" />
                                )}
                              </button>
                              <span className="font-mono text-ink-muted tabular-nums">
                                {formatClock(msg.created)}
                              </span>
                            </div>
                          </div>

                          <p className="whitespace-pre-wrap break-words text-[13.5px] leading-[1.68] text-ink-primary">
                            {msg.content}
                          </p>

                          {(capabilities.rework_run || mentionedTask || mentionedArtifact) && (
                            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-rule/75 pt-2.5">
                              <div className="flex flex-wrap items-center gap-2">
                                {capabilities.rework_run && (
                                  <Button
                                    size="sm"
                                    variant="primary"
                                    onClick={() => onPrefillRework(msg.content, mentionedTask)}
                                  >
                                    {t('supervisor.prefillRework')}
                                  </Button>
                                )}
                                {mentionedTask && (
                                  <Button size="sm" onClick={() => onLocateNode(mentionedTask.id)}>
                                    {t('supervisor.locateNode')}
                                  </Button>
                                )}
                                {mentionedArtifact && capabilities.view_artifacts && (
                                  <Button
                                    size="sm"
                                    onClick={() => onOpenArtifact(mentionedArtifact)}
                                  >
                                    {t('supervisor.viewRawReport')}
                                  </Button>
                                )}
                              </div>
                              {mentionedTask && (
                                <span
                                  title={mentionedTask.label}
                                  className="font-mono text-[11px] text-ink-muted truncate max-w-[220px]"
                                >
                                  {mentionedTask.label}
                                </span>
                              )}
                            </div>
                          )}
                        </article>
                      );
                    })
                  )}

                  {threadBusy && (
                    <div className="border-l-2 border-patina/60 pl-4 py-1.5 flex items-center gap-2 text-[12.5px] text-patina">
                      <span className="h-1.5 w-1.5 rounded-full bg-patina status-dot-running shrink-0" />
                      <span>{t('supervisor.thinking')}</span>
                    </div>
                  )}

                  <div ref={threadEndRef} />
                </div>
              </div>

              {capabilities.chat_supervisor && (
                <div className="relative shrink-0 bg-canvas px-5 sm:px-8 pb-4 pt-1">
                  <div
                    aria-hidden="true"
                    className="pointer-events-none absolute inset-x-0 -top-6 h-6 bg-gradient-to-t from-canvas to-transparent"
                  />
                  <div className="mx-auto w-full max-w-[760px]">
                    {composerNode}
                  </div>
                </div>
              )}
            </>
          )}
        </div>

        {/* RIGHT DOCKED CONTEXT RAIL (DESKTOP) */}
        {desktopRailOpen && (
          <aside
            aria-label={t('supervisor.contextTitle')}
            className="hidden lg:flex w-[272px] xl:w-[296px] shrink-0 flex-col border-l border-rule bg-rail/50 min-h-0"
          >
            {contextRailContent}
          </aside>
        )}

        {/* RIGHT SLIDE-OVER CONTEXT DRAWER (TABLET / MOBILE) */}
        <div
          data-open={mobileRailOpen ? 'true' : 'false'}
          onClick={() => setMobileRailOpen(false)}
          aria-hidden="true"
          className="foundry-drawer-scrim fixed inset-0 z-30 bg-black/50 lg:hidden"
        />
        <aside
          aria-label={t('supervisor.contextTitle')}
          aria-hidden={!mobileRailOpen}
          data-side="right"
          data-open={mobileRailOpen ? 'true' : 'false'}
          className="foundry-studio-drawer fixed inset-y-0 right-0 z-40 flex w-[280px] max-w-[85vw] flex-col border-l border-rule bg-rail shadow-2xl lg:hidden"
        >
          {mobileRailOpen ? contextRailContent : null}
        </aside>
      </div>

      {previewLightbox && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={previewLightbox.name}
          onClick={() => setPreviewLightbox(null)}
          className="foundry-dialog-overlay fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-6"
        >
          <div
            onClick={(ev) => ev.stopPropagation()}
            className="relative flex max-h-[90vh] max-w-[90vw] flex-col gap-2 rounded-[10px] border border-rule-strong bg-bench p-3 shadow-2xl"
          >
            <div className="flex items-center justify-between gap-4 px-1">
              <span className="truncate font-mono text-[12px] text-ink-secondary">
                {previewLightbox.name}
              </span>
              <button
                type="button"
                aria-label={t('supervisor.closeImagePreview')}
                onClick={() => setPreviewLightbox(null)}
                className="foundry-btn inline-flex h-7 w-7 items-center justify-center rounded-[5px] text-ink-muted hover:bg-hover hover:text-ink-primary shrink-0"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <img
              src={previewLightbox.src}
              alt={previewLightbox.name}
              className="max-h-[78vh] max-w-[84vw] rounded-[6px] object-contain"
            />
          </div>
        </div>
      )}
    </div>
  );
}
