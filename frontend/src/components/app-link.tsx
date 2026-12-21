import type { ComponentProps } from 'react';
import { Link, useRouter, type AnyRouter } from '@tanstack/react-router';

/**
 * Links to another dashboard page without reloading it, so saved queries and
 * drafts survive. A page rendered outside the router keeps a plain link.
 */
export function AppLink({
  href,
  keepScroll = false,
  ...props
}: ComponentProps<'a'> & {
  readonly href: string;
  /** For a link whose click handler moves to a place on the current page. */
  readonly keepScroll?: boolean;
}) {
  const router = useRouter({ warn: false }) as AnyRouter | undefined;
  if (!router) return <a href={href} {...props} />;
  const url = new URL(href, 'https://opswatch.invalid');
  // The generated route types only accept literals. These paths are app data.
  const target = {
    to: url.pathname,
    search: router.options.parseSearch(url.search),
    hash: url.hash.slice(1) || undefined,
    activeOptions: { exact: true, includeHash: true },
    activeProps: {},
    resetScroll: !keepScroll,
  } as unknown as ComponentProps<typeof Link>;
  return <Link {...target} {...props} />;
}
