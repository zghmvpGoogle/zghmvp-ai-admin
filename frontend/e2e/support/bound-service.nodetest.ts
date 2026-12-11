// node --test 运行（pnpm test:e2e-support）；文件名不用 .test/.spec，避免被 Playwright 当作用例收集
import assert from 'node:assert/strict'
import { spawn, type ChildProcess } from 'node:child_process'
import { createServer as createHttpServer, type Server } from 'node:http'
import { createServer as createNetServer } from 'node:net'
import { after, test } from 'node:test'

import {
  allocateEphemeralPort,
  listListeningPids,
  PortConflictError,
  requireLsof,
  startOnBoundPort,
} from './bound-service.ts'

const HOST = '127.0.0.1'
const servers: Server[] = []
const children: ChildProcess[] = []

after(() => {
  for (const server of servers) {
    server.close()
  }
  for (const child of children) {
    stopGroup(child)
  }
})

function stopGroup(child: ChildProcess): void {
  if (child.pid !== undefined && child.exitCode === null && child.signalCode === null) {
    try {
      process.kill(-child.pid, 'SIGKILL')
    } catch {
      // 进程组已退出
    }
  }
}

/** 本次启动的“服务”：在给定端口上应答 /health，绑定失败时把错误写到 stderr 后退出。 */
function spawnHealthService(port: number, extraScript = ''): ChildProcess {
  const script = [
    "const http = require('node:http');",
    extraScript,
    "const server = http.createServer((req, res) => { res.setHeader('content-type', 'application/json');",
    "res.end(JSON.stringify({ status: 'ok', owner: 'mine' })); });",
    "server.on('error', (err) => { process.stderr.write(String(err.message) + '\\n'); process.exit(1); });",
    `server.listen(${String(port)}, '${HOST}');`,
  ].join(' ')
  const child = spawn(process.execPath, ['-e', script], { detached: true, stdio: ['ignore', 'ignore', 'pipe'] })
  children.push(child)
  return child
}

/** 轮询 /health；子进程提前退出时抛出带 stderr 的错误（与全栈夹具的就绪等待一致）。 */
async function waitHealthy(child: ChildProcess, port: number): Promise<void> {
  let stderr = ''
  child.stderr?.on('data', (chunk: Buffer) => {
    stderr += chunk.toString()
  })
  const deadline = Date.now() + 10_000
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`服务在就绪前退出：${stderr}`)
    }
    try {
      const response = await fetch(`http://${HOST}:${String(port)}/health`, { signal: AbortSignal.timeout(500) })
      const body = (await response.json()) as { status?: string }
      if (body.status === 'ok') {
        return
      }
    } catch {
      // 尚未监听
    }
    await new Promise((resolveDelay) => setTimeout(resolveDelay, 50))
  }
  throw new Error('服务就绪超时')
}

async function stopAttempt(child: ChildProcess): Promise<void> {
  stopGroup(child)
  await new Promise((resolveDelay) => setTimeout(resolveDelay, 100))
}

async function listenForeignHealthServer(): Promise<number> {
  const server = createHttpServer((_req, res) => {
    res.setHeader('content-type', 'application/json')
    res.end(JSON.stringify({ status: 'ok', owner: 'foreign' }))
  })
  servers.push(server)
  await new Promise<void>((resolveListen) => server.listen(0, HOST, resolveListen))
  const address = server.address()
  assert.ok(address !== null && typeof address !== 'string')
  return address.port
}

function allocatorReturningFirst(port: number): (host: string) => Promise<number> {
  let calls = 0
  return (host) => {
    calls += 1
    return calls === 1 ? Promise.resolve(port) : allocateEphemeralPort(host)
  }
}

void test('健康检查被端口上的外来服务应答时不认作自己的服务，换端口重试', async () => {
  // 外来服务也应答 {"status":"ok"}：只看健康检查会把它当成本次启动的服务（审查复现的跨轮端口相撞）
  const foreignPort = await listenForeignHealthServer()
  const retries: string[] = []
  const { port, child } = await startOnBoundPort({
    label: '测试服务',
    host: HOST,
    allocatePort: allocatorReturningFirst(foreignPort),
    // 外来服务先应答健康检查；本进程延迟 1 秒才尝试绑定，确保就绪等待先拿到外来应答
    spawnOnPort: (p) =>
      spawnHealthService(p, p === foreignPort ? 'require("node:child_process").execSync("sleep 1");' : ''),
    waitReady: waitHealthy,
    stopAttempt,
    onRetry: (message) => retries.push(message),
  })
  assert.notEqual(port, foreignPort)
  assert.equal(retries.length, 1)
  assert.match(retries[0] ?? '', /不是本次启动的进程 \d+ 或其后代/)
  assert.deepEqual(listListeningPids(port), [child.pid])
  const body = (await (await fetch(`http://${HOST}:${String(port)}/health`)).json()) as { owner: string }
  assert.equal(body.owner, 'mine')
})

void test('监听进程在子进程的后代里且另起了进程组（如 pnpm exec 启动的 Vite）时认作自己的服务', async () => {
  const retries: string[] = []
  const { port, child } = await startOnBoundPort({
    label: '测试服务',
    host: HOST,
    // 子进程只是外壳：另起 detached 孙进程去监听，与 pnpm exec 把 Vite 放进新进程组的情形一致
    spawnOnPort: (p) => {
      const shell = spawn(
        process.execPath,
        [
          '-e',
          [
            "const { spawn } = require('node:child_process');",
            `const grandchild = spawn(process.execPath, ['-e', ${JSON.stringify(
              `require('node:http').createServer((q, r) => r.end(JSON.stringify({ status: 'ok' }))).listen(${String(p)}, '${HOST}')`,
            )}], { detached: true, stdio: 'ignore' });`,
            "process.on('SIGTERM', () => { process.kill(-grandchild.pid, 'SIGKILL'); process.exit(0) });",
            'setInterval(() => {}, 10_000);',
          ].join(' '),
        ],
        { detached: true, stdio: ['ignore', 'ignore', 'pipe'] },
      )
      children.push(shell)
      return shell
    },
    waitReady: waitHealthy,
    stopAttempt,
    onRetry: (message) => retries.push(message),
  })
  assert.equal(retries.length, 0)
  const listeners = listListeningPids(port)
  assert.equal(listeners.length, 1)
  assert.notEqual(listeners[0], child.pid)
  if (child.pid !== undefined) {
    process.kill(-child.pid, 'SIGTERM')
  }
})

void test('子进程因端口被占用绑定失败（EADDRINUSE）时换端口重试', async () => {
  const blocker = createNetServer()
  await new Promise<void>((resolveListen) => blocker.listen(0, HOST, resolveListen))
  const address = blocker.address()
  assert.ok(address !== null && typeof address !== 'string')
  try {
    const retries: string[] = []
    const { port } = await startOnBoundPort({
      label: '测试服务',
      host: HOST,
      allocatePort: allocatorReturningFirst(address.port),
      spawnOnPort: (p) => spawnHealthService(p),
      waitReady: waitHealthy,
      stopAttempt,
      onRetry: (message) => retries.push(message),
    })
    assert.notEqual(port, address.port)
    assert.equal(retries.length, 1)
    assert.match(retries[0] ?? '', /EADDRINUSE/)
  } finally {
    blocker.close()
  }
})

void test('前一次尝试的端口占用不影响下一次尝试的失败判定（各次尝试共用追加日志时）', async () => {
  // 全栈夹具里同一服务的各次尝试写同一份追加日志，就绪等待抛出的错误带整份日志尾部
  const blocker = createNetServer()
  await new Promise<void>((resolveListen) => blocker.listen(0, HOST, resolveListen))
  const address = blocker.address()
  assert.ok(address !== null && typeof address !== 'string')
  let sharedLog = ''
  let spawns = 0
  try {
    await assert.rejects(
      startOnBoundPort({
        label: '测试服务',
        host: HOST,
        allocatePort: allocatorReturningFirst(address.port),
        spawnOnPort: (p) => {
          spawns += 1
          // 第 1 次绑定被占端口而 EADDRINUSE；之后每次都是与端口无关的配置错误
          const child = spawnHealthService(
            p,
            spawns === 1 ? '' : "process.stderr.write('invalid startup configuration\\n'); process.exit(3);",
          )
          child.stderr?.on('data', (chunk: Buffer) => {
            sharedLog += chunk.toString()
          })
          return child
        },
        waitReady: async (child, p) => {
          try {
            await waitHealthy(child, p)
          } catch {
            throw new Error(`服务在就绪前退出，日志尾部：\n${sharedLog}`)
          }
        },
        stopAttempt,
      }),
      /invalid startup configuration/,
    )
    assert.equal(spawns, 2)
    assert.match(sharedLog, /EADDRINUSE/)
  } finally {
    blocker.close()
  }
})

void test('与端口无关的启动失败直接抛出，不重试', async () => {
  const retries: string[] = []
  await assert.rejects(
    startOnBoundPort({
      label: '测试服务',
      host: HOST,
      spawnOnPort: (p) => spawnHealthService(p, "process.stderr.write('配置错误\\n'); process.exit(3);"),
      waitReady: waitHealthy,
      stopAttempt,
      onRetry: (message) => retries.push(message),
    }),
    /配置错误/,
  )
  assert.equal(retries.length, 0)
})

void test('端口冲突持续出现时按次数上限失败，不无限重试', async () => {
  const foreignPort = await listenForeignHealthServer()
  await assert.rejects(
    startOnBoundPort({
      label: '测试服务',
      host: HOST,
      allocatePort: () => Promise.resolve(foreignPort),
      spawnOnPort: (p) => spawnHealthService(p, 'require("node:child_process").execSync("sleep 1");'),
      waitReady: waitHealthy,
      stopAttempt,
      maxAttempts: 2,
    }),
    PortConflictError,
  )
})

void test('缺少 lsof 时开跑前即报错', () => {
  requireLsof()
  assert.throws(() => {
    requireLsof({ ...process.env, PATH: '/nonexistent' })
  }, /E2E 需要 lsof/)
})
