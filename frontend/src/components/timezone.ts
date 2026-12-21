import { createContext, useContext } from 'react';
import { timestamp } from '../components';

/** The monitor's configured timezone. Lazy routes read it without a snapshot. */
export const Timezone = createContext<string | undefined>(undefined);

/** Formats saved Studio work the same way as monitoring evidence. */
export function useTimeFormat() {
  const timezone = useContext(Timezone);
  return (value?: number | null) =>
    timestamp(value, timezone, { seconds: false, missing: 'Not recorded' });
}
