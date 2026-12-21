import { ArrowUpRight } from 'lucide-react';
import { Button } from '@/components/ui/button';
import type { NightlyThreads } from '../../types';

const uuid = '[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}';
const threadPath = new RegExp(`^${uuid}/(?:mcp%3A)?${uuid}$`);
const slots = [
  ['coding', 'Coding'],
  ['bugs', 'Bug review'],
  ['quality', 'Quality & security'],
  ['bugs2', 'Bug review · Round 2'],
  ['quality2', 'Quality & security · Round 2'],
] as const;

export function NightlyThreadLinks({
  job,
}: {
  readonly job: { id: string; nightly_threads?: NightlyThreads };
}) {
  const links = job.nightly_threads;
  if (!links) return null;
  // Only construct the desktop thread route. Never accept a supplied URL,
  // an app command, or a query string that could prefill a prompt.
  const items = slots.flatMap(([key, label]) => {
    const path = links[key];
    if (typeof path !== 'string' || !threadPath.test(path)) return [];
    const first =
      (key === 'bugs' || key === 'quality') && (links.bugs2 || links.quality2);
    const text = first ? `${label} · Round 1` : label;
    return [
      <Button key={key} variant="link" size="sm" asChild>
        <a
          href={`t3code://threads/${path}`}
          aria-label={`Open ${text} thread for ${job.id} in T3 Code Nightly`}
        >
          {text}
          <ArrowUpRight data-icon="inline-end" aria-hidden="true" />
        </a>
      </Button>,
    ];
  });
  if (!items.length) return null;
  return (
    <fieldset
      className="m-0 mt-2 flex min-w-0 flex-wrap items-center gap-y-1 border-0 p-0 text-xs"
      aria-label={`T3 Code Nightly threads for ${job.id}`}
    >
      <span className="mr-1 text-muted-foreground">
        Open in T3 Code Nightly
      </span>
      {items}
    </fieldset>
  );
}
