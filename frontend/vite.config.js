import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const API_TARGET = process.env.VITE_API_TARGET || 'http://localhost:5001'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 3000,
    proxy: {
      '/api': { target: API_TARGET, changeOrigin: true },
      '/health': { target: API_TARGET, changeOrigin: true },
      '/webhook': { target: API_TARGET, changeOrigin: true },
    },
  },
  build: {
    // Flask serves this directory directly.
    outDir: '../backend/dist',
    emptyOutDir: true,
  },
})
