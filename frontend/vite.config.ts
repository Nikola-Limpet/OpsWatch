import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import tailwindcss from '@tailwindcss/vite';
import type { Plugin } from 'vite';
import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import { devBackendOrigin, devCsrfPlugin } from './dev/backend.ts';

const noticesFile = 'assets/THIRD-PARTY-LICENSES.txt';

// Vite collects notices from JavaScript chunks. CSS imports and fonts need
// their own notices in the same file served by the dashboard.
const styleNotices: Plugin = {
  name: 'opswatch-style-notices',
  apply: 'build',
  generateBundle: {
    order: 'post',
    handler(_, bundle) {
      const notices = bundle[noticesFile];
      if (notices?.type !== 'asset')
        throw new Error('Missing bundled licenses');
      const files = {
        'DM Sans': './node_modules/@fontsource-variable/dm-sans/LICENSE',
        'Geist Mono': '../src/opswatch/dashboard_assets/FONT-LICENSE.txt',
        shadcn: './node_modules/shadcn/LICENSE.md',
        tailwindcss: './node_modules/tailwindcss/LICENSE',
        'tw-animate-css': './node_modules/tw-animate-css/LICENSE',
      };
      for (const [name, path] of Object.entries(files)) {
        const license = readFileSync(new URL(path, import.meta.url), 'utf8')
          .split('\n')
          .map((line) => line.trimEnd())
          .join('\n');
        notices.source += `\n\n## ${name}\n\n${license.trim()}\n`;
      }
      notices.source = String(notices.source).replaceAll('\r\n', '\n');
    },
  },
};

export default defineConfig(({ command }) => {
  const backend = devBackendOrigin(
    command === 'serve' ? process.env.OPSWATCH_DEV_BACKEND : undefined,
  );
  const proxy = { target: backend, changeOrigin: false };
  return {
    plugins: [react(), tailwindcss(), devCsrfPlugin(backend), styleNotices],
    resolve: {
      alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
    },
    base: '/',
    build: {
      outDir: '../src/opswatch/dashboard_assets/web',
      emptyOutDir: true,
      cssCodeSplit: false,
      license: { fileName: noticesFile },
      rolldownOptions: {
        // FastAPI supplies this bundled font in both local and relay builds.
        external: ['/assets/geist-mono.woff2'],
        output: {
          entryFileNames: 'assets/app.js',
          chunkFileNames: 'assets/[name]-[hash].js',
          assetFileNames: (asset) =>
            asset.names.some((name) => name.endsWith('.css'))
              ? 'assets/app.css'
              : 'assets/[name]-[hash][extname]',
          codeSplitting: {
            groups: [
              {
                name: 'react',
                test: /node_modules[\\/](?:react|react-dom|scheduler)[\\/]/,
                priority: 30,
              },
              {
                name: 'assistant-ui',
                test: /node_modules[\\/]@assistant-ui[\\/]react[\\/]/,
                priority: 20,
              },
              {
                name: 'markdown',
                test: /node_modules[\\/](?:react-markdown|@assistant-ui[\\/]react-markdown)[\\/]/,
                priority: 10,
              },
            ],
          },
        },
      },
    },
    server: {
      proxy: {
        '/api': proxy,
        '/favicons': proxy,
        '/assets/geist-sans.woff2': proxy,
        '/assets/geist-mono.woff2': proxy,
        '/assets/THIRD-PARTY-LICENSES.txt': proxy,
      },
    },
    test: {
      environment: 'jsdom',
      setupFiles: ['./src/test/setup.ts'],
      restoreMocks: true,
      globals: true,
    },
  };
});
