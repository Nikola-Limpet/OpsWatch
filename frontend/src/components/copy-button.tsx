import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Check, Copy } from 'lucide-react';
import { cn } from '@/lib/utils';
import { Hint } from './hint';
import { Button } from './ui/button';

/**
 * Copies recorded text. Without children it is an icon beside the text it
 * copies. With children it is a labelled action that reports its result.
 */
export function CopyButton({
  text,
  label,
  copied = 'Copied',
  unavailable = 'Clipboard unavailable. Select the text to copy it.',
  className,
  children,
}: {
  readonly text: string;
  readonly label: string;
  readonly copied?: string;
  readonly unavailable?: string;
  readonly className?: string;
  readonly children?: ReactNode;
}) {
  const [result, setResult] = useState<{ text: string; ok: boolean }>();
  // A poll can replace the text. Never claim that the new value was copied.
  const current = result?.text === text ? result : undefined;
  const ok = current?.ok;
  useEffect(() => {
    if (!ok || children) return;
    const timer = window.setTimeout(() => setResult(undefined), 2000);
    return () => window.clearTimeout(timer);
  }, [ok, children]);
  const attempt = useRef(0);
  async function copy() {
    const id = ++attempt.current;
    setResult(undefined);
    try {
      await navigator.clipboard.writeText(text);
      if (id === attempt.current) setResult({ text, ok: true });
    } catch {
      if (id === attempt.current) setResult({ text, ok: false });
    }
  }
  const Icon = ok ? Check : Copy;
  const message = current ? (
    <output
      className={cn('text-xs', current.ok && !children && 'sr-only')}
    >
      {current.ok ? copied : unavailable}
    </output>
  ) : null;
  if (children)
    return (
      <>
        <Button
          type="button"
          variant="outline"
          className={className}
          onClick={copy}
        >
          <Icon data-icon="inline-start" aria-hidden="true" />
          {children}
        </Button>
        {message}
      </>
    );
  return (
    <>
      <Hint label={label}>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className={cn('copy-button', ok && 'healthy', className)}
          aria-label={label}
          onClick={copy}
        >
          <Icon aria-hidden="true" />
        </Button>
      </Hint>
      {message}
    </>
  );
}

/** A command or identifier that stays on one line with its copy action. */
export function CopyableCode({
  text,
  label,
  children,
}: {
  readonly text: string;
  readonly label: string;
  readonly children?: ReactNode;
}) {
  return (
    <span className="copyable-code">
      {children ?? <code>{text}</code>}
      <CopyButton text={text} label={label} />
    </span>
  );
}
