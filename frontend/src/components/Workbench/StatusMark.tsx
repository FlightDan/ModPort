import { Check } from 'lucide-react';
import { cn } from '../ui/Primitives';

export function toneFor(state?: string | null, run = false) {
  if (state === 'launching') return run ? 'brass' : 'patina';
  if (['running', 'completed', 'succeeded', 'preparing', 'preparing_workspace', 'submitting'].includes(state ?? '')) return 'patina';
  if (['queued', 'waiting', 'blocked', 'cancelled', 'recovery_required'].includes(state ?? '')) return 'brass';
  if (['failed', 'interrupted', 'abandoned', 'timed_out', 'rejected'].includes(state ?? '')) return 'oxide';
  return 'neutral';
}

export function statusColor(state?: string | null, run = false) {
  return { patina: 'text-patina', brass: 'text-brass', oxide: 'text-oxide', neutral: 'text-ink-muted' }[toneFor(state, run)];
}

export function taskSurface(state: string, selected = false) {
  return cn(
    state === 'running' || state === 'launching'
      ? 'border-patina bg-patina-tint'
      : state === 'failed'
        ? 'border-oxide-rule bg-oxide-tint hover:border-oxide'
        : state === 'blocked' || state === 'queued' || state === 'waiting'
          ? 'border-brass-rule bg-brass-tint hover:border-brass'
          : 'border-rule bg-bench hover:border-rule-strong',
    selected && 'ring-1 ring-rule-strong ring-offset-1 ring-offset-canvas',
  );
}

export function StatusMark({ state, run = false }: { state?: string | null; run?: boolean }) {
  if (state === 'completed' || state === 'succeeded') {
    return <Check aria-hidden className="h-3.5 w-3.5 shrink-0 text-patina" />;
  }
  const pulse = state === 'running' || (run
    ? state === 'preparing' || state === 'preparing_workspace'
    : state === 'launching');
  return (
    <span aria-hidden className={cn(
      'inline-block h-1.5 w-1.5 shrink-0 rounded-full',
      { patina: 'bg-patina', brass: 'bg-brass', oxide: 'bg-oxide', neutral: 'border border-ink-muted bg-transparent' }[toneFor(state, run)],
      pulse && 'status-dot-running',
    )} />
  );
}
