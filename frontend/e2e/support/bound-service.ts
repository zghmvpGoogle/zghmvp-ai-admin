import { spawnSync, type ChildProcess } from 'node:child_process'
import { createServer } from 'node:net'

// 全栈服务端口以实际绑定为准：先向系统要一个空闲端口再交给子进程绑定，中间的窗口期可能被其他进程（并行 worker、
// 另一轮 E2E、本机其他服务）抢占。抢占有两种表现：子进程绑定失败退出（EADDRINUSE），或子进程还没退出时
// 健康检查被别人的服务应答。两种都视为端口冲突，停掉本次子进程换端口重试；就绪后还要核验该端口上的全部监听
// 进程都是本次启动的子进程或其后代，确认应答的是自己的服务。按进程树而不是进程组核验：`pnpm exec` 会把真正的
// pnpm 与 Vite 放进新的进程组。

const DEFAULT_MAX_ATTEMPTS = 5
const ADDRESS_IN_USE_PATTERN = /EADDRINUSE|address already in use|is already in use/i

export class PortConflictError extends Error {
  override name = 'PortConflictError'
}

export function allocateEphemeralPort(host: string): Promise<number> {
  return new Promise((resolvePort, rejectPort) => {
    const server = createServer()
    server.unref()
    server.once('error', rejectPort)
    server.listen(0, host, () => {
      const address = server.address()
      if (address === null || typeof address === 'string') {
        server.close(() => {
          rejectPort(new Error(`无法在 ${host} 上分配临时端口`))
        })
        return
      }
      const { port } = address
      server.close((closeErr) => {
        if (closeErr) {
          rejectPort(closeErr)
          return
        }
        resolvePort(port)
      })
    })
  })
}

/** 列出在 TCP 端口上处于 LISTEN 状态的进程号（任意地址族）。 */
export function listListeningPids(port: number): number[] {
  const result = spawnSync('lsof', ['-nP', '-a', `-iTCP:${String(port)}`, '-sTCP:LISTEN', '-Fp'], {
    encoding: 'utf8',
  })
  if (result.error) {
    throw new Error(`无法调用 lsof 核验端口 ${String(port)} 的监听进程：${result.error.message}`)
  }
  // lsof 找不到匹配项时退出码为 1 且无输出
  if (result.status !== 0 && result.stdout.trim() !== '') {
    throw new Error(`lsof 核验端口 ${String(port)} 失败：${result.stderr.trim()}`)
  }
  return result.stdout
    .split(/\r?\n/)
    .filter((line) => line.startsWith('p'))
    .map((line) => Number.parseInt(line.slice(1), 10))
    .filter((pid) => Number.isInteger(pid) && pid > 0)
}

function snapshotParentPids(): Map<number, number> {
  const result = spawnSync('ps', ['-axo', 'pid=,ppid='], { encoding: 'utf8' })
  if (result.status !== 0) {
    throw new Error(`无法读取进程树：${result.stderr.trim()}`)
  }
  const parents = new Map<number, number>()
  for (const line of result.stdout.split(/\r?\n/)) {
    const parts = line.trim().split(/\s+/)
    if (parts.length !== 2) {
      continue
    }
    const pid = Number.parseInt(parts[0], 10)
    const ppid = Number.parseInt(parts[1], 10)
    if (Number.isInteger(pid) && Number.isInteger(ppid)) {
      parents.set(pid, ppid)
    }
  }
  return parents
}

function isSameOrDescendant(pid: number, ancestor: number, parents: Map<number, number>): boolean {
  let current: number | undefined = pid
  while (current !== undefined && current > 1) {
    if (current === ancestor) {
      return true
    }
    current = parents.get(current)
  }
  return false
}

/** 核验端口上的全部监听进程都是 rootPid 本身或其后代，否则抛出 PortConflictError。 */
export function assertPortOwnedByProcessTree(label: string, port: number, rootPid: number): void {
  const pids = listListeningPids(port)
  if (pids.length === 0) {
    throw new PortConflictError(`${label}已应答健康检查，但端口 ${String(port)} 上没有监听进程`)
  }
  const parents = snapshotParentPids()
  const foreign = pids.filter((pid) => !isSameOrDescendant(pid, rootPid, parents))
  if (foreign.length > 0) {
    throw new PortConflictError(
      `${label}端口 ${String(port)} 上的监听进程 ${foreign.join(', ')} 不是本次启动的进程 ${String(rootPid)} 或其后代`,
    )
  }
}

function isPortConflict(error: unknown): boolean {
  if (error instanceof PortConflictError) {
    return true
  }
  return error instanceof Error && ADDRESS_IN_USE_PATTERN.test(error.message)
}

export interface StartOnBoundPortParams {
  label: string
  host: string
  /** 以 detached 方式在给定端口启动服务，子进程即进程组组长。 */
  spawnOnPort: (port: number) => ChildProcess
  /** 等待服务就绪；子进程提前退出时须抛出带日志尾部的错误，以便识别端口占用。 */
  waitReady: (child: ChildProcess, port: number) => Promise<void>
  /** 停掉一次失败尝试的整个进程组。 */
  stopAttempt: (child: ChildProcess) => Promise<void>
  allocatePort?: (host: string) => Promise<number>
  maxAttempts?: number
  onRetry?: (message: string) => void
}

/** 启动服务并以实际绑定为准确定端口：端口冲突时换端口重试，其他启动失败直接抛出。 */
export async function startOnBoundPort(params: StartOnBoundPortParams): Promise<{ port: number; child: ChildProcess }> {
  const allocatePort = params.allocatePort ?? allocateEphemeralPort
  const maxAttempts = params.maxAttempts ?? DEFAULT_MAX_ATTEMPTS
  for (let attempt = 1; ; attempt += 1) {
    const port = await allocatePort(params.host)
    const child = params.spawnOnPort(port)
    try {
      if (child.pid === undefined) {
        throw new Error(`${params.label}未能启动（没有进程号）`)
      }
      await params.waitReady(child, port)
      assertPortOwnedByProcessTree(params.label, port, child.pid)
      return { port, child }
    } catch (error) {
      await params.stopAttempt(child)
      if (!isPortConflict(error) || attempt >= maxAttempts) {
        throw error
      }
      params.onRetry?.(
        `${params.label}端口 ${String(port)} 冲突，换端口重试（第 ${String(attempt)} 次）：${
          error instanceof Error ? error.message.split('\n')[0] : String(error)
        }`,
      )
    }
  }
}
