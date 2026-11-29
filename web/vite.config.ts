/// <reference types="vitest/config" />
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      // changeOrigin must stay false: the API refuses a POST whose Origin does
      // not match its Host.
      '/api': { target: 'http://127.0.0.1:8765', changeOrigin: false },
    },
  },
  test: { environment: 'jsdom', restoreMocks: true, unstubGlobals: true },
})
