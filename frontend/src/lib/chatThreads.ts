import type { ChatMessage, ChatThreadSummary } from '../api/types';
import { generateUuidHex } from './format';

export const DEFAULT_SUPERVISOR_THREAD_ID = 'default';

export function normalizeSupervisorThreadId(raw: string | null | undefined): string {
  const trimmed = (raw || '').trim();
  return trimmed || DEFAULT_SUPERVISOR_THREAD_ID;
}

export function createSupervisorThreadId(): string {
  return `t-${generateUuidHex().slice(0, 12)}`;
}

const NODE_CITATION_RE = /^\[(?:Context\s+)?Node:\s*([^\r\n]+)\](?:\r?\n|$)([\s\S]*)$/;
const FILLER_PREFIX_RE =
  /^(?:请问一下|请问|帮我看看|帮我看下|帮我分析一下|帮我排查一下|帮我|麻烦看看|你好|您好|please\s+help\s+me\s+check|can\s+you\s+check|could\s+you\s+explain|help\s+me|hello|hi)[\s,，:：!！?？。、-]*/i;
const MARKDOWN_STRIP_RE = /[#>*`]+/g;
const CLAUSE_SPLIT_RE = /[\r\n。！？!?；;]+/;

export function parseUserMessageCitation(content: string): { citedNode: string | null; body: string } {
  const match = (content || '').match(NODE_CITATION_RE);
  if (!match) {
    return { citedNode: null, body: content || '' };
  }
  return { citedNode: match[1].trim(), body: match[2] };
}

export function deriveFallbackThreadTitle(
  rawText: string,
  attachmentName?: string,
  labels?: { newTitle: string; imageOnly: string },
): string {
  const parsed = parseUserMessageCitation(rawText);
  const body = parsed.body.trim();
  if (body) {
    const cleaned = body.replace(MARKDOWN_STRIP_RE, '');
    let candidate = cleaned.replace(/\s+/g, ' ').trim();
    const stripped = candidate.replace(FILLER_PREFIX_RE, '').trim();
    if (stripped.length >= 4) {
      candidate = stripped;
    }
    const clauses = candidate
      .split(CLAUSE_SPLIT_RE)
      .map((c) => c.trim())
      .filter(Boolean);
    if (clauses.length > 0 && clauses[0].length >= 4) {
      candidate = clauses[0];
    }
    candidate = candidate.replace(/\s+/g, ' ').trim();
    if (candidate) {
      return candidate.length > 24 ? `${candidate.slice(0, 24)}…` : candidate;
    }
  }
  const att = (attachmentName || '').trim();
  if (att) {
    return att.length > 24 ? `${att.slice(0, 24)}…` : att;
  }
  return labels?.imageOnly ?? '图片消息';
}

export interface ResolvedSupervisorThread {
  id: string;
  messages: ChatMessage[];
  title: string;
  titleSource: 'llm' | 'fallback';
  turnCount: number;
  messageCount: number;
  latestCreated: number;
  draftRank: number;
  isBlankDraft: boolean;
}

export function resolveSupervisorThreads({
  messages = [],
  threadSummaries = [],
  draftThreadIds = [],
  includeDefaultWhenEmpty = false,
  labels,
}: {
  messages?: ChatMessage[];
  threadSummaries?: ChatThreadSummary[];
  draftThreadIds?: string[];
  includeDefaultWhenEmpty?: boolean;
  labels: { newTitle: string; imageOnly: string };
}): ResolvedSupervisorThread[] {
  const messagesById = new Map<string, ChatMessage[]>();
  for (const msg of messages) {
    const tid = normalizeSupervisorThreadId(msg.thread_id);
    const list = messagesById.get(tid);
    if (list) list.push(msg);
    else messagesById.set(tid, [msg]);
  }

  const summaryById = new Map<string, ChatThreadSummary>();
  for (const sum of threadSummaries) {
    const tid = normalizeSupervisorThreadId(sum.thread_id);
    summaryById.set(tid, sum);
  }

  const allIds = new Set<string>([...messagesById.keys(), ...summaryById.keys()]);
  const orderRank = new Map<string, number>();
  draftThreadIds.forEach((tid, idx) => {
    const norm = normalizeSupervisorThreadId(tid);
    allIds.add(norm);
    orderRank.set(norm, idx + 1);
  });

  if (allIds.size === 0 && includeDefaultWhenEmpty) {
    allIds.add(DEFAULT_SUPERVISOR_THREAD_ID);
  }

  const resolved: ResolvedSupervisorThread[] = Array.from(allIds).map((id) => {
    const msgs = messagesById.get(id) ?? [];
    const summary = summaryById.get(id);
    const firstUser = msgs.find((m) => m.role === 'user') ?? null;
    const firstAtt = firstUser?.attachments?.[0]?.name || '';
    const msgTurnCount = msgs.filter((m) => m.role === 'user').length;
    const turnCount = msgTurnCount > 0 ? msgTurnCount : summary?.turn_count ?? 0;
    const messageCount = msgs.length > 0 ? msgs.length : summary?.message_count ?? 0;
    const latestMsgCreated = msgs.reduce(
      (acc, m) => (typeof m.created === 'number' && m.created > acc ? m.created : acc),
      0,
    );
    const latestCreated = Math.max(latestMsgCreated, summary?.updated_at ?? 0);
    const isBlankDraft = msgTurnCount === 0 && (summary?.turn_count ?? 0) === 0;

    let title: string;
    let titleSource: 'llm' | 'fallback' = 'fallback';
    if (summary?.title_source === 'llm' && summary.title.trim()) {
      title = summary.title.trim();
      titleSource = 'llm';
    } else if (isBlankDraft) {
      title = labels.newTitle;
    } else if (summary?.title?.trim()) {
      title = summary.title.trim();
    } else if (firstUser) {
      title = deriveFallbackThreadTitle(firstUser.content, firstAtt, labels);
    } else {
      title = labels.imageOnly;
    }

    return {
      id,
      messages: msgs,
      title,
      titleSource,
      turnCount,
      messageCount,
      latestCreated,
      draftRank: orderRank.get(id) ?? 0,
      isBlankDraft,
    };
  });

  resolved.sort((a, b) => {
    if (a.isBlankDraft !== b.isBlankDraft) return a.isBlankDraft ? -1 : 1;
    if (a.isBlankDraft && b.isBlankDraft) return b.draftRank - a.draftRank;
    if (b.latestCreated !== a.latestCreated) return b.latestCreated - a.latestCreated;
    return a.id.localeCompare(b.id);
  });

  return resolved;
}
