import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

const base = '/emotion/'

export default defineConfig({
  base,
  plugins: [vue()],
  server: {
    port: 5173,
    proxy: {
      [`${base}api`]: {
        target: 'http://localhost:8000',
        changeOrigin: true,
        ws: true,
        rewrite: path => path.replace(base, '/'),
      },
    },
  },
})
