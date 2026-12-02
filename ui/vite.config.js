import { defineConfig, loadEnv, normalizePath } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'node:path'
import { createRequire } from 'node:module'
import { viteStaticCopy } from 'vite-plugin-static-copy'

const require = createRequire(import.meta.url)
const pdfjsRoot = path.dirname(require.resolve('pdfjs-dist/package.json'))

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const apiProxyTarget = env.VITE_API_PROXY_TARGET || 'http://api:8001'
  const marqoProxyTarget = env.VITE_MARQO_PROXY_TARGET || 'http://marqo:8882'

  return {
    plugins: [
      tailwindcss(),
      react(),
      viteStaticCopy({
        targets: ['cmaps', 'standard_fonts', 'wasm'].map(directory => ({
          src: normalizePath(path.join(pdfjsRoot, directory)),
          dest: 'pdfjs',
        })),
      }),
    ],
    resolve: {
      alias: {
        '@': path.resolve(__dirname, './src'),
      },
    },
    server: {
      host: '0.0.0.0',
      port: 3000,
      allowedHosts: true,
      watch: {
        usePolling: true,
        interval: 1000,
      },
      proxy: {
        '/api': {
          target: apiProxyTarget,
          changeOrigin: true,
          rewrite: (requestPath) => requestPath.replace(/^\/api/, '')
        },
        '/marqo': {
          target: marqoProxyTarget,
          changeOrigin: true,
          rewrite: (requestPath) => requestPath.replace(/^\/marqo/, '')
        }
      }
    }
  }
})
