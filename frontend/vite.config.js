import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5174,
    proxy: {
      '/api': { target: 'http://localhost:8002', changeOrigin: true },
      '/v1': { target: 'http://localhost:8002', changeOrigin: true },
      '/health': { target: 'http://localhost:8002', changeOrigin: true },
      '/ready': { target: 'http://localhost:8002', changeOrigin: true },
      '/metrics': { target: 'http://localhost:8002', changeOrigin: true },
    },
  },
});

