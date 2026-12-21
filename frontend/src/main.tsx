import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { setNonce } from 'get-nonce';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { App, createAppRouter, redirectLegacyHash } from './App';
import './theme.css';
import './styles.css';

// Radix's scroll lock creates a style element when a dialog opens.
const nonce = document.querySelector<HTMLMetaElement>('meta[property="csp-nonce"]')?.nonce;
if (nonce && nonce !== '__OPSWATCH_STYLE_NONCE__') setNonce(nonce);

try {
  document.documentElement.classList.toggle(
    'dark',
    localStorage.getItem('opswatch-theme') === 'dark',
  );
} catch {
  // Render the light preset when the browser blocks storage.
}

redirectLegacyHash();
const client = new QueryClient({
  defaultOptions: { mutations: { retry: false } },
});
const router = createAppRouter();
const root = document.getElementById('root')!;
// Radix portals hide the app from assistive technology while a modal is open.
// Keep keyboard and pointer focus out of the same background until it is restored.
new MutationObserver(() => {
  root.inert = root.getAttribute('aria-hidden') === 'true';
}).observe(root, { attributes: true, attributeFilter: ['aria-hidden'] });

createRoot(root).render(
  <StrictMode>
    <QueryClientProvider client={client}>
      <App router={router} />
    </QueryClientProvider>
  </StrictMode>,
);
