import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  // Matches the legislation frontend: the app posts to a same-origin /search,
  // and a thin Flask app proxies that to the Modal-hosted index. Without the
  // server running, App.jsx falls back to the local demo index.
  server: {
    proxy: {
      '/search': 'http://localhost:5000',
      '/committees': 'http://localhost:5000',
    },
  },
})
