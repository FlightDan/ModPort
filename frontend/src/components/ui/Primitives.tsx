import * as Dialog from '@radix-ui/react-dialog';
import * as SwitchPrimitive from '@radix-ui/react-switch';
import { clsx, type ClassValue } from 'clsx';
import { X } from 'lucide-react';
import React from 'react';
import { twMerge } from 'tailwind-merge';

export function cn(...inputs: ClassValue[]): string {
  return twMerge(clsx(inputs));
}

export type ButtonVariant = 'default' | 'primary' | 'danger' | 'ghost';
export type ButtonSize = 'sm' | 'md';

export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant = 'default', size = 'md', type = 'button', ...props }, ref) => {
    return (
      <button
        ref={ref}
        type={type}
        className={cn(
          'foundry-btn inline-flex items-center justify-center gap-1.5 rounded-[4px] border font-medium whitespace-nowrap select-none disabled:opacity-45 disabled:cursor-not-allowed',
          size === 'sm' ? 'h-7 px-2.5 text-[12px]' : 'h-[34px] px-3.5 text-[12px]',
          variant === 'default' &&
            'bg-bench border-rule text-ink-primary hover:bg-hover hover:border-rule-strong',
          variant === 'primary' &&
            'bg-patina border-patina text-patina-ink font-semibold hover:bg-patina-hover hover:border-patina-hover',
          variant === 'danger' &&
            'bg-oxide-tint border-oxide-rule text-oxide-text hover:bg-oxide-tint-hover hover:border-oxide',
          variant === 'ghost' &&
            'bg-transparent border-transparent text-ink-secondary hover:bg-elevated hover:text-ink-primary',
          className,
        )}
        {...props}
      />
    );
  },
);
Button.displayName = 'Button';

export type PillTone = 'patina' | 'oxide' | 'brass' | 'neutral';

export function StatusPill({
  tone = 'neutral',
  dot = false,
  pulse = false,
  className,
  children,
}: {
  tone?: PillTone;
  dot?: boolean;
  pulse?: boolean;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5 rounded-[4px] border px-2 py-0.5 text-[11px] font-medium leading-[1.3] whitespace-nowrap',
        tone === 'patina' && 'bg-patina-tint border-patina-rule text-patina',
        tone === 'oxide' && 'bg-oxide-tint border-oxide-rule text-oxide-text',
        tone === 'brass' && 'bg-brass-tint border-brass-rule text-brass',
        tone === 'neutral' && 'bg-bench border-rule text-ink-secondary',
        className,
      )}
    >
      {dot && (
        <span
          className={cn(
            'inline-block h-1.5 w-1.5 rounded-full shrink-0',
            tone === 'patina' && 'bg-patina',
            tone === 'oxide' && 'bg-oxide',
            tone === 'brass' && 'bg-brass',
            tone === 'neutral' && 'bg-ink-muted',
            pulse && 'status-dot-running',
          )}
        />
      )}
      {children}
    </span>
  );
}

export function Switch({
  checked,
  onCheckedChange,
  disabled,
  'aria-label': ariaLabel,
  id,
}: {
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  disabled?: boolean;
  'aria-label'?: string;
  id?: string;
}) {
  return (
    <SwitchPrimitive.Root
      id={id}
      checked={checked}
      onCheckedChange={onCheckedChange}
      disabled={disabled}
      aria-label={ariaLabel}
      className={cn(
        'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition-colors duration-150 disabled:opacity-45',
        checked ? 'bg-patina border-patina' : 'bg-elevated border-rule-strong',
      )}
    >
      <SwitchPrimitive.Thumb
        className={cn(
          'block h-3.5 w-3.5 rounded-full bg-ink-primary transition-transform duration-150',
          checked ? 'translate-x-[18px] bg-patina-ink' : 'translate-x-[2px]',
        )}
      />
    </SwitchPrimitive.Root>
  );
}

export const Input = React.forwardRef<HTMLInputElement, React.InputHTMLAttributes<HTMLInputElement>>(
  ({ className, ...props }, ref) => (
    <input
      ref={ref}
      className={cn(
        'h-[34px] w-full rounded-[4px] border border-rule bg-canvas px-2.5 text-[12.5px] text-ink-primary placeholder:text-ink-muted focus:border-patina focus:outline-none disabled:opacity-50',
        className,
      )}
      {...props}
    />
  ),
);
Input.displayName = 'Input';

export const Select = React.forwardRef<HTMLSelectElement, React.SelectHTMLAttributes<HTMLSelectElement>>(
  ({ className, ...props }, ref) => (
    <select
      ref={ref}
      className={cn(
        'h-[34px] w-full rounded-[4px] border border-rule bg-canvas px-2.5 text-[12.5px] text-ink-primary focus:border-patina focus:outline-none disabled:opacity-50',
        className,
      )}
      {...props}
    />
  ),
);
Select.displayName = 'Select';

export const Textarea = React.forwardRef<HTMLTextAreaElement, React.TextareaHTMLAttributes<HTMLTextAreaElement>>(
  ({ className, ...props }, ref) => (
    <textarea
      ref={ref}
      className={cn(
        'w-full rounded-[4px] border border-rule bg-canvas p-2.5 text-[12.5px] text-ink-primary placeholder:text-ink-muted focus:border-patina focus:outline-none disabled:opacity-50 resize-y',
        className,
      )}
      {...props}
    />
  ),
);
Textarea.displayName = 'Textarea';

export function FoundryModal({
  open,
  onOpenChange,
  title,
  description,
  maxWidthClass = 'max-w-[580px]',
  children,
  footer,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description?: string;
  maxWidthClass?: string;
  children: React.ReactNode;
  footer?: React.ReactNode;
}) {
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="foundry-dialog-overlay fixed inset-0 z-50 bg-black/65 backdrop-blur-[1px]" />
        <Dialog.Content
          className={cn(
            'foundry-dialog-content fixed left-1/2 top-1/2 z-50 w-[calc(100vw-24px)] -translate-x-1/2 -translate-y-1/2 rounded-[6px] border border-rule-strong bg-bench text-ink-primary shadow-2xl flex flex-col max-h-[88dvh]',
            maxWidthClass,
          )}
        >
          <div className="flex items-start justify-between gap-3 border-b border-rule px-5 py-4 shrink-0">
            <div className="min-w-0">
              <Dialog.Title className="text-[15px] font-semibold text-ink-primary leading-snug">
                {title}
              </Dialog.Title>
              {description && (
                <Dialog.Description className="mt-1 text-[12px] text-ink-secondary leading-relaxed">
                  {description}
                </Dialog.Description>
              )}
            </div>
            <Dialog.Close asChild>
              <button
                type="button"
                aria-label="Close"
                className="foundry-btn inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-[4px] border border-transparent text-ink-secondary hover:bg-hover hover:text-ink-primary"
              >
                <X className="h-4 w-4" />
              </button>
            </Dialog.Close>
          </div>
          <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4">{children}</div>
          {footer && (
            <div className="flex items-center justify-end gap-2 border-t border-rule px-5 py-3 bg-canvas/60 shrink-0">
              {footer}
            </div>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
