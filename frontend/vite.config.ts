import { resolve } from 'node:path';
import { defineConfig } from 'vite';
import vue from '@vitejs/plugin-vue';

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
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
  },
});
