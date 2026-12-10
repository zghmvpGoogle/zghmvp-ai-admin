/// <reference types="vitest/config" />
import babel from '@rolldown/plugin-babel'
import tailwindcss from '@tailwindcss/vite'
import { tanstackRouter } from '@tanstack/router-plugin/vite'
import react, { reactCompilerPreset } from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

const apiProxyTarget = process.env.VITE_API_PROXY_TARGET?.trim() || 'http://127.0.0.1:8000'

const apiProxy = {
  '/api': {
    target: apiProxyTarget,
    changeOrigin: true,
  },
}

export default defineConfig({
  // E2E 全栈夹具为每个 Vite 实例指定独立的依赖预构建缓存目录（位于 node_modules/.vite-e2e 下），
  // 避免并发实例互相删除或替换共享的 node_modules/.vite
  cacheDir: process.env.E2E_VITE_CACHE_DIR?.trim() || undefined,
  build: {
    sourcemap: 'hidden',
  },
  resolve: {
    tsconfigPaths: true,
  },
  server: {
    proxy: apiProxy,
  },
  preview: {
    proxy: apiProxy,
  },
  plugins: [
    // TanStack Router 插件必须放在 React 插件之前；Vitest 单测关闭虚拟分包转换以避免并发冷启动超时
    tanstackRouter({
      target: 'react',
      autoCodeSplitting: !process.env.VITEST,
      routeFileIgnorePattern: '\\.test\\.tsx?$',
    }),
    react(),
    babel({ presets: [reactCompilerPreset()] }),
    tailwindcss(),
  ],
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    // 整应用测试在高负载机器上的墙钟预算（Vitest 默认 5 秒）：负载下实测单个用例最长约 6.8 秒，取约 3 倍余量；
    // 须高于 src/test/setup.ts 的 asyncUtilTimeout（#234）。不要给单个用例另加超时或重试
    testTimeout: 20_000,
    include: ['src/**/*.test.{ts,tsx}'],
    passWithNoTests: true,
  },
})
