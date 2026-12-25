import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { defineConfig } from 'vite';
import vue from '@vitejs/plugin-vue';

function readBackendAppVersion(): string {
  try {
    const src = readFileSync(resolve(__dirname, '../src/company_bid/version.py'), 'utf-8');
    const match = src.match(/APP_VERSION\s*=\s*["']([^"']+)["']/);
    if (match?.[1]) return match[1].trim();
  } catch {
    // Fallback when built outside repo root
  }
  return process.env.VITE_APP_VERSION || '2026.12.25';
}

const appVersion = readBackendAppVersion();
const apiTarget = process.env.VITE_API_TARGET || 'http://127.0.0.1:8000';

const proxyEntry = {
  target: apiTarget,
  changeOrigin: false,
  configure(proxy: { on: (event: string, cb: (proxyReq: { setHeader: (k: string, v: string) => void }) => void) => void }) {
    proxy.on('proxyReq', (proxyReq) => {
      proxyReq.setHeader('origin', apiTarget);
    });
  },
};

export default defineConfig({
  base: '/app/',
  plugins: [vue()],
  define: {
    __APP_VERSION__: JSON.stringify(appVersion),
  },
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
    },
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/auth': proxyEntry,
      '/company': proxyEntry,
      '/projects': proxyEntry,
      '/healthz': proxyEntry,
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
  },
});
