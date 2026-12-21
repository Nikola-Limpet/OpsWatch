import { useSyncExternalStore } from 'react';
import { useRouter, type AnyRouter } from '@tanstack/react-router';

function onPopState(listener: () => void) {
  window.addEventListener('popstate', listener);
  return () => window.removeEventListener('popstate', listener);
}

/** Follows one URL search parameter, with or without a router around the page. */
export function useSearchParam(key: string) {
  const router = useRouter({ warn: false }) as AnyRouter | undefined;
  return useSyncExternalStore(router ? router.history.subscribe : onPopState, () =>
    new URLSearchParams(
      router ? router.history.location.search : window.location.search,
    ).get(key),
  );
}
