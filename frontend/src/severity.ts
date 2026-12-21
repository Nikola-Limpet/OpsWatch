import type { Health } from './types';

/**
 * One meaning per color wherever findings and proposals are ranked. Critical
 * and high need action, medium needs a look, and the rest stays quiet.
 */
export function severityTone(severity?: string | null): Health {
  switch (severity?.toLowerCase()) {
    case 'critical':
    case 'high':
      return 'critical';
    case 'medium':
      return 'warning';
    default:
      return 'unknown';
  }
}

export function sentenceCase(value: string) {
  return value.charAt(0).toUpperCase() + value.slice(1);
}

/**
 * Stable React keys for recorded rows without an ID. Two rows can be equal
 * once their secrets are masked, so repeats are numbered in order.
 */
export function keyed<Item>(
  items: readonly Item[],
  identify: (item: Item) => string,
) {
  const seen = new Map<string, number>();
  return items.map((item) => {
    const identity = identify(item);
    const count = (seen.get(identity) ?? 0) + 1;
    seen.set(identity, count);
    return { key: `${count}:${identity}`, item };
  });
}
