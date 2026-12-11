import { spawn, type ChildProcess } from 'node:child_process'
import { rmSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { test as base } from '@playwright/test'

import { startOnBoundPort } from './bound-service.ts'
import { createE2EViteCacheRoot, stopProcessGroup, stopProcessGroupSync } from './fullstack-harness.ts'
import { warmViteModuleGraph } from './vite-warmup.ts'

// 品牌主题与平台租户页的纯前端用例（chromium 项目，接口由 page.route 拦截）所用的 Vite 开发服务器。
// 按 worker 由夹具启动，不用 Playwright 全局 webServer：全局 webServer 在每段运行开始前启动，固定端口被占用或
// Vite 项目锁被本机另一个 Vite 持有时，会让与它无关的串行段也整段失败。这里端口以实际绑定为准（bound-service.ts），
// 依赖缓存目录独立，带 --bypass-lock，只有用到它的 worker 才会启动。

const FRONTEND_DIR = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')
const READY_PATH = '/e2e/brand-theme-harness.html'
const STARTUP_TIMEOUT_MS = 60_000
const POLL_INTERVAL_MS = 150

export interface BrandViteServer {
  readonly url: string
  readonly pgid: number
  stop: () => Promise<void>
}

async function waitForHttpOk(child: ChildProcess, url: string): Promise<void> {
  const deadline = Date.now() + STARTUP_TIMEOUT_MS
  let lastError = '尚未收到响应'
  while (Date.now() < deadline) {
    if (child.exitCode !== null || child.signalCode !== null) {
      throw new Error(
        `品牌主题 Vite 在就绪前退出（exitCode=${String(child.exitCode)}，signal=${String(child.signalCode)}）`,
      )
    }
    try {
      const response = await fetch(url, { signal: AbortSignal.timeout(1_000) })
      if (response.ok) {
        return
      }
      lastError = `HTTP ${String(response.status)}`
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error)
    }
    await new Promise((resolveDelay) => {
      setTimeout(resolveDelay, POLL_INTERVAL_MS)
    })
  }
  throw new Error(`品牌主题 Vite 启动超时（${String(STARTUP_TIMEOUT_MS)}ms），最后状态：${lastError}`)
}

export async function startBrandVite(): Promise<BrandViteServer> {
  const cacheRoot = createE2EViteCacheRoot('brand')
  let pgid: number | null = null
  const emergencyStop = (): void => {
    stopProcessGroupSync(pgid, 1_500)
    rmSync(cacheRoot, { recursive: true, force: true })
  }
  process.on('exit', emergencyStop)
  try {
    const { port, child } = await startOnBoundPort({
      label: '品牌主题 Vite',
      host: 'localhost',
      spawnOnPort: (candidatePort) => {
        const spawned = spawn(
          'pnpm',
          ['exec', 'vite', '--host', 'localhost', '--port', String(candidatePort), '--strictPort', '--bypass-lock'],
          {
            cwd: FRONTEND_DIR,
            env: { ...process.env, E2E_VITE_CACHE_DIR: join(cacheRoot, 'brand') },
            detached: true,
            stdio: ['ignore', 'pipe', 'pipe'],
          },
        )
        pgid = spawned.pid ?? null
        return spawned
      },
      waitReady: (spawned, candidatePort) =>
        waitForHttpOk(spawned, `http://localhost:${String(candidatePort)}${READY_PATH}`),
      stopAttempt: async (spawned) => {
        await stopProcessGroup(spawned.pid ?? null)
      },
    })
    const url = `http://localhost:${String(port)}`
    await warmViteModuleGraph(url)
    const resolvedPgid = child.pid as number
    return {
      url,
      pgid: resolvedPgid,
      stop: async () => {
        try {
          await stopProcessGroup(resolvedPgid)
        } finally {
          rmSync(cacheRoot, { recursive: true, force: true })
          process.off('exit', emergencyStop)
        }
      },
    }
  } catch (error) {
    emergencyStop()
    process.off('exit', emergencyStop)
    throw error
  }
}

export const test = base.extend<object, { brandVite: BrandViteServer }>({
  brandVite: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const server = await startBrandVite()
      try {
        await provide(server)
      } finally {
        await server.stop()
      }
    },
    { scope: 'worker', timeout: 120_000 },
  ],
  baseURL: async ({ brandVite }, provide) => {
    await provide(brandVite.url)
  },
})

export { expect } from '@playwright/test'
