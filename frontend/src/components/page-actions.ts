import { createContext } from 'react';

// Lazy routes own their actions while the shell owns the shared toolbar.
export const PageActions = createContext<HTMLElement | null>(null);
