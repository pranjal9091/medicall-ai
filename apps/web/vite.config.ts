/// <reference types="vitest" />
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'path';

const apiTarget = process.env.VITE_PROXY_API_TARGET ?? 'http://127.0.0.1:8000';
const wsTarget = process.env.VITE_PROXY_WS_TARGET ?? 'ws://127.0.0.1:8000';
const voiceTarget = process.env.VITE_PROXY_VOICE_TARGET ?? 'http://127.0.0.1:8001';

const sharedProxy = {
  '/api': {
    target: apiTarget,
    changeOrigin: true,
  },
  '/ws': {
    target: wsTarget,
    ws: true,
  },
  '/webrtc': {
    target: voiceTarget,
    changeOrigin: true,
  },
  '/health': {
    target: voiceTarget,
    changeOrigin: true,
  },
  '/readiness': {
    target: voiceTarget,
    changeOrigin: true,
  },
};

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    port: 5173,
    proxy: sharedProxy,
  },
  preview: {
    port: 5173,
    proxy: sharedProxy,
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    css: false,
  },
});
