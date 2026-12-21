import { ArrowUpRight } from 'lucide-react';
import { Disclosure } from '@/components/disclosure';
import { Button } from '@/components/ui/button';
import type { NightlyJob } from '../../types';

const uuid = '[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}';
const threadPath = new RegExp(`^${uuid}/(?:mcp%3A)?${uuid}$`);
const slots = [
  ['coding', 'Coding'],
  ['bugs', 'Bug review'],
  ['quality', 'Quality & security'],
  ['bugs2', 'Bug review · Round 2'],
  ['quality2', 'Quality & security · Round 2'],
] as const;

export function NightlyThreadLinks({ job }: { readonly job: NightlyJob }) {
  const links = job.nightly_threads;
  if (!links) return null;
  // Construct only the desktop thread route. Never accept a URL, app command
  // or query string that could prefill a prompt, including from older calls.
  const entries = slots.flatMap(([key, label]) => {
    const path = links[key];
    if (typeof path !== 'string' || !threadPath.test(path)) return [];
    const first =
      (key === 'bugs' || key === 'quality') && (links.bugs2 || links.quality2);
    const text = first ? `${label} · Round 1` : label;
    const history = job.nightly_thread_history?.[key];
    const calls = new Map<number, string>();
    if (Array.isArray(history)) {
      for (const item of history.slice(0, 65)) {
        if (
          Number.isInteger(item?.call) &&
          item.call >= 1 &&
          item.call <= 65 &&
          typeof item.path === 'string' &&
          threadPath.test(item.path)
        )
          calls.set(item.call, item.path);
      }
    }
    const latest = Math.max(...calls.keys());
    if (calls.get(latest) !== path) {
      return [{ key, text, path, current: true }];
    }
    return Array.from(calls, ([call, destination]) => ({
      key: `${key}-${call}`,
      text: `${text} · Call ${call}`,
      path: destination,
      current: call === latest,
    }));
  });
  if (!entries.length) return null;
  function renderLink({ key, text, path }: (typeof entries)[number]) {
    return (
      <Button
        key={key}
        variant="link"
        size="sm"
        className="h-auto max-w-full whitespace-normal text-left"
        asChild
      >
        <a
          href={`t3code://threads/${path}`}
          aria-label={`Open ${text} thread for ${job.id} in T3 Code Nightly`}
        >
          {text}
          <ArrowUpRight data-icon="inline-end" aria-hidden="true" />
        </a>
      </Button>
    );
  }
  const earlier = entries.filter((entry) => !entry.current);
  return (
    <fieldset
      className="m-0 mt-2 flex min-w-0 flex-wrap items-center gap-y-1 border-0 p-0 text-xs"
      aria-label={`T3 Code Nightly threads for ${job.id}`}
    >
      <span className="mr-1 text-muted-foreground">
        Open in T3 Code Nightly
      </span>
      {entries.filter((entry) => entry.current).map(renderLink)}
      {earlier.length ? (
        <Disclosure
          label={`Earlier calls (${earlier.length})`}
          className="min-w-0 basis-full"
        >
          <div className="flex flex-wrap gap-y-1">
            {earlier.map(renderLink)}
          </div>
        </Disclosure>
      ) : null}
    </fieldset>
  );
}
