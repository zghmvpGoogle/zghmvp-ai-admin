// node --test 运行（pnpm test:e2e-support）
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { createServer } from 'node:http'
import { dirname, resolve } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

import { startBrandVite } from './brand-vite.ts'
import { stopProcessGroup } from './fullstack-harness.ts'

const FRONTEND_DIR = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')

void test(
  '原默认端口被外来服务占用、且本检出另有 Vite 持有项目锁时，品牌主题 Vite 仍能启动并提供页面',
  { timeout: 180_000 },
  async () => {
    // 外来 HTTP 服务占住原全局 webServer 的默认端口并返回 200
    const foreign = createServer((_req, res) => {
      res.end('foreign')
    })
    await new Promise<void>((resolveListen) => foreign.listen(5173, 'localhost', resolveListen)).catch(() => undefined)
    // 本检出另起一个不带 --bypass-lock 的 Vite（如开发者正在跑 pnpm dev），持有 Vite 项目锁
    const devVite = spawn('pnpm', ['exec', 'vite', '--host', 'localhost', '--port', '0'], {
      cwd: FRONTEND_DIR,
      detached: true,
      stdio: 'ignore',
    })
    try {
      const server = await startBrandVite()
      try {
        const response = await fetch(`${server.url}/e2e/brand-theme-harness.html`)
        assert.equal(response.status, 200)
        assert.notEqual(server.url, 'http://localhost:5173')
      } finally {
        await server.stop()
      }
    } finally {
      await stopProcessGroup(devVite.pid ?? null)
      foreign.close()
    }
  },
)
