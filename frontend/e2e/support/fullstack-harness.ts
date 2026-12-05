import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { createWriteStream, mkdirSync, readFileSync, type WriteStream } from 'node:fs'
import { createServer } from 'node:net'
import { dirname, resolve } from 'node:path'
import { StringDecoder } from 'node:string_decoder'
import { fileURLToPath } from 'node:url'

const SUPPORT_DIR = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(SUPPORT_DIR, '..', '..')
const REPO_ROOT = resolve(FRONTEND_DIR, '..')
const BACKEND_DIR = resolve(REPO_ROOT, 'backend')
const LOGS_DIR = resolve(FRONTEND_DIR, 'e2e-diagnostics', 'logs')

const TEST_PG_ADMIN_URL_ENV = 'TEST_POSTGRES_ADMIN_URL'
const E2E_RUN_ID_ENV = 'E2E_RUN_ID'
const DEFAULT_DB_PREFIX = 'zghmvp_e2e_slice1'
const DB_PREFIX_PATTERN = /^zghmvp_e2e_[a-z0-9_]{0,24}$/
const RUN_ID_PATTERN = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/
const SERVER_STARTUP_TIMEOUT_MS = 30_000
const HEALTH_POLL_INTERVAL_MS = 150
const PROCESS_STOP_TIMEOUT_MS = 5_000
const PROCESS_POLL_INTERVAL_MS = 50
const SIGKILL_WAIT_TIMEOUT_MS = 1_500

export interface CreatePlatformAdminInput {
  username: string
  displayName: string
  email: string
}

export interface CreatedPlatformAdminCliResult {
  username: string
  displayName: string
  email: string
  initialPassword: string
}

export interface ResetPlatformAdminPasswordInput {
  account: string
  operator: string
  reason: string
}

export interface ResetPlatformAdminPasswordCliResult {
  username: string
  email: string
  revokedSessionCount: number
  temporaryPassword: string
}

export interface TenantDatabaseInspection {
  database: string
  exists: boolean
  comment: string | null
}

export interface PlatformAccountInspection {
  exists: boolean
  accountId: string | null
  status: string | null
}

export interface StartFullstackEnvOptions {
  dbPrefix?: string
  runId?: string
  /** 是否同时拉起真实 Procrastinate worker 进程（S2 及后续异步任务场景启用）。 */
  startWorker?: boolean
  /** 仅用于中断清理韧性测试：在停止子进程组后、执行删库前挂起钩子。 */
  beforeDropDatabase?: () => Promise<void>
}

export interface FullstackEnv {
  readonly baseURL: string
  readonly backendURL: string
  readonly databaseName: string
  readonly runId: string
  readonly backendPid: number
  readonly frontendPid: number
  readonly workerPid: number | null
  readonly backendLogPath: string
  readonly frontendLogPath: string
  readonly workerLogPath: string | null
  readonly harnessLogPath: string
  createPlatformAdmin: (input: CreatePlatformAdminInput) => Promise<CreatedPlatformAdminCliResult>
  resetPlatformAdminPassword: (input: ResetPlatformAdminPasswordInput) => Promise<ResetPlatformAdminPasswordCliResult>
  createConflictTenantDatabase: (tenantCode: string) => Promise<{ database: string }>
  dropConflictTenantDatabase: (tenantCode: string) => Promise<void>
  inspectTenantDatabase: (tenantCode: string) => Promise<TenantDatabaseInspection>
  inspectPlatformAccount: (username: string) => Promise<PlatformAccountInspection>
  installStep5FailureTrigger: (tenantCode: string) => Promise<void>
  removeStep5FailureTrigger: () => Promise<void>
  stop: () => Promise<void>
}

interface CommandOutput {
  exitCode: number
  stdout: string
  stderr: string
}

interface CreateDbPayload {
  database: string
  run_id: string
  platform_database_url: string
}

function redactSensitiveText(input: string): string {
  return input
    .replaceAll(/(postgresql(?:\+psycopg)?:\/\/[^:/@\s]+:)[^@\s]+@/g, '$1***@')
    .replaceAll(/(TOKEN_SIGNING_KEY|PASSWORD)\s*[=:]\s*[^\s]+/gi, '$1=***')
    .replaceAll(/((?:初始密码|临时密码)[^：:\r\n]*[：:])\s*[^\s]+/g, '$1 ***')
}

function requireTestPostgresAdminUrl(): string {
  const raw = process.env[TEST_PG_ADMIN_URL_ENV]?.trim() ?? ''
  if (!raw) {
    throw new Error(
      `缺少环境变量 ${TEST_PG_ADMIN_URL_ENV}：端到端验收必须在真实 PostgreSQL 18 上运行` +
        '（例如 postgresql+psycopg://postgres:postgres@localhost:5432/postgres）',
    )
  }
  return raw
}

function resolveDbPrefix(rawPrefix?: string): string {
  const clean = (rawPrefix ?? DEFAULT_DB_PREFIX).trim().replace(/_+$/, '')
  if (!DB_PREFIX_PATTERN.test(clean)) {
    throw new Error(`无效的 E2E 临时库前缀：${clean}（须以 zghmvp_e2e_ 开头且仅包含小写字母、数字和下划线）`)
  }
  return clean
}

function resolveRunId(rawRunId?: string): string {
  const candidate = (rawRunId ?? process.env[E2E_RUN_ID_ENV] ?? '').trim() || `local-${randomBytes(6).toString('hex')}`
  if (!RUN_ID_PATTERN.test(candidate)) {
    throw new Error(`无效的 E2E run_id：${candidate}（须为 1–64 位，以字母或数字开头，仅允许字母、数字、.、_、-）`)
  }
  return candidate
}

function sleepSync(ms: number): void {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms)
}

function allocateFreePort(host: string): Promise<number> {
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

function runCommand(
  command: string,
  args: readonly string[],
  options: { cwd: string; env: NodeJS.ProcessEnv; detached?: boolean; onSpawn?: (child: ChildProcess) => void },
): Promise<CommandOutput> {
  return new Promise((resolveOutput, rejectOutput) => {
    const child = spawn(command, args, {
      cwd: options.cwd,
      env: options.env,
      detached: options.detached ?? false,
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    options.onSpawn?.(child)

    const stdoutChunks: Buffer[] = []
    const stderrChunks: Buffer[] = []

    child.stdout.on('data', (chunk: Buffer) => {
      stdoutChunks.push(chunk)
    })
    child.stderr.on('data', (chunk: Buffer) => {
      stderrChunks.push(chunk)
    })
    child.once('error', rejectOutput)
    child.once('close', (code) => {
      resolveOutput({
        exitCode: code ?? 1,
        stdout: Buffer.concat(stdoutChunks).toString('utf8'),
        stderr: Buffer.concat(stderrChunks).toString('utf8'),
      })
    })
  })
}

function parseCreateDbPayload(stdout: string): CreateDbPayload {
  const lines = stdout
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
  const lastLine = lines.at(-1)
  if (!lastLine) {
    throw new Error('scripts.e2e_db create 未输出临时库元数据 JSON')
  }
  const parsed: unknown = JSON.parse(lastLine)
  if (
    typeof parsed !== 'object' ||
    parsed === null ||
    !('database' in parsed) ||
    !('run_id' in parsed) ||
    !('platform_database_url' in parsed) ||
    typeof parsed.database !== 'string' ||
    typeof parsed.run_id !== 'string' ||
    typeof parsed.platform_database_url !== 'string'
  ) {
    throw new Error('scripts.e2e_db create 输出的 JSON 结构不符合预期')
  }
  return {
    database: parsed.database,
    run_id: parsed.run_id,
    platform_database_url: parsed.platform_database_url,
  }
}

function readLogTail(logPath: string, maxLines = 40): string {
  try {
    const content = readFileSync(logPath, 'utf8')
    const lines = content.split(/\r?\n/)
    return redactSensitiveText(lines.slice(-maxLines).join('\n').trim())
  } catch {
    return ''
  }
}

/** 按负进程组 ID（-pgid）核验整个进程组是否仍存在：仅返回 ESRCH 时视为全组彻底退出。 */
export function isProcessGroupAlive(pgid: number | null | undefined): boolean {
  if (pgid === null || pgid === undefined || pgid <= 0) {
    return false
  }
  try {
    process.kill(-pgid, 0)
    return true
  } catch (error) {
    return (error as NodeJS.ErrnoException).code !== 'ESRCH'
  }
}

function signalProcessGroup(pgid: number, signal: NodeJS.Signals): void {
  try {
    process.kill(-pgid, signal)
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code
    if (code !== 'ESRCH') {
      try {
        process.kill(pgid, signal)
      } catch {
        // 进程已退出时忽略
      }
    }
  }
}

/** 异步优雅终止整个进程组（先 SIGTERM 等待全组 -pgid 消失，超时再升级 SIGKILL 并等待退出）。 */
export async function stopProcessGroup(
  pgid: number | null | undefined,
  graceTimeoutMs: number = PROCESS_STOP_TIMEOUT_MS,
): Promise<void> {
  if (pgid === null || pgid === undefined || pgid <= 0 || !isProcessGroupAlive(pgid)) {
    return
  }

  signalProcessGroup(pgid, 'SIGTERM')
  const graceDeadline = Date.now() + graceTimeoutMs
  while (Date.now() < graceDeadline) {
    if (!isProcessGroupAlive(pgid)) {
      return
    }
    await new Promise<void>((resolveDelay) => {
      setTimeout(resolveDelay, PROCESS_POLL_INTERVAL_MS)
    })
  }

  if (!isProcessGroupAlive(pgid)) {
    return
  }
  signalProcessGroup(pgid, 'SIGKILL')
  const killDeadline = Date.now() + SIGKILL_WAIT_TIMEOUT_MS
  while (Date.now() < killDeadline) {
    if (!isProcessGroupAlive(pgid)) {
      return
    }
    await new Promise<void>((resolveDelay) => {
      setTimeout(resolveDelay, PROCESS_POLL_INTERVAL_MS)
    })
  }
}

/** 同步优雅终止整个进程组（供信号/退出紧急清理路径使用：先 SIGTERM 限时等待，超时再 SIGKILL）。 */
export function stopProcessGroupSync(
  pgid: number | null | undefined,
  graceTimeoutMs: number = PROCESS_STOP_TIMEOUT_MS,
): void {
  if (pgid === null || pgid === undefined || pgid <= 0 || !isProcessGroupAlive(pgid)) {
    return
  }

  signalProcessGroup(pgid, 'SIGTERM')
  const graceDeadline = Date.now() + graceTimeoutMs
  while (Date.now() < graceDeadline) {
    if (!isProcessGroupAlive(pgid)) {
      return
    }
    sleepSync(PROCESS_POLL_INTERVAL_MS)
  }

  if (!isProcessGroupAlive(pgid)) {
    return
  }
  signalProcessGroup(pgid, 'SIGKILL')
  const killDeadline = Date.now() + SIGKILL_WAIT_TIMEOUT_MS
  while (Date.now() < killDeadline) {
    if (!isProcessGroupAlive(pgid)) {
      return
    }
    sleepSync(PROCESS_POLL_INTERVAL_MS)
  }
}

async function waitForHealthEndpoint(params: {
  label: string
  url: string
  child: ChildProcess
  logPath: string
  timeoutMs: number
}): Promise<void> {
  const deadline = Date.now() + params.timeoutMs
  let lastError = '尚未收到响应'

  while (Date.now() < deadline) {
    if (params.child.exitCode !== null || params.child.signalCode !== null) {
      const tail = readLogTail(params.logPath)
      throw new Error(
        `${params.label}在就绪前异常退出（exitCode=${String(params.child.exitCode)}，signal=${String(params.child.signalCode)}）\n${tail}`,
      )
    }

    try {
      const response = await fetch(params.url, { signal: AbortSignal.timeout(1_000) })
      if (response.ok) {
        const body: unknown = await response.json()
        if (typeof body === 'object' && body !== null && 'status' in body && body.status === 'ok') {
          return
        }
        lastError = `健康检查响应体异常：${JSON.stringify(body)}`
      } else {
        lastError = `HTTP ${String(response.status)}`
      }
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error)
    }

    await new Promise<void>((resolveDelay) => {
      setTimeout(resolveDelay, HEALTH_POLL_INTERVAL_MS)
    })
  }

  const tail = readLogTail(params.logPath)
  throw new Error(`${params.label}启动超时（${String(params.timeoutMs)}ms），最后状态：${lastError}\n${tail}`)
}

async function waitForWorkerHealth(params: {
  child: ChildProcess
  env: NodeJS.ProcessEnv
  logPath: string
  timeoutMs: number
}): Promise<void> {
  const deadline = Date.now() + params.timeoutMs
  let lastError = '尚未检测到活跃 worker 心跳'

  while (Date.now() < deadline) {
    if (params.child.exitCode !== null || params.child.signalCode !== null) {
      const tail = readLogTail(params.logPath)
      throw new Error(
        `真实 Procrastinate worker 在就绪前异常退出（exitCode=${String(params.child.exitCode)}，signal=${String(params.child.signalCode)}）\n${tail}`,
      )
    }

    const probe = await runCommand(
      'uv',
      ['run', '--directory', BACKEND_DIR, 'python', '-m', 'app.tasks.worker', 'healthcheck'],
      { cwd: REPO_ROOT, env: params.env },
    )
    if (probe.exitCode === 0) {
      return
    }
    lastError = redactSensitiveText(probe.stderr.trim() || probe.stdout.trim() || `exit=${String(probe.exitCode)}`)

    await new Promise<void>((resolveDelay) => {
      setTimeout(resolveDelay, HEALTH_POLL_INTERVAL_MS)
    })
  }

  const tail = readLogTail(params.logPath)
  throw new Error(
    `真实 Procrastinate worker 启动超时（${String(params.timeoutMs)}ms），最后状态：${lastError}\n${tail}`,
  )
}

function attachProcessLogs(child: ChildProcess, stream: WriteStream): void {
  const pipeRedactedLines = (readable: NodeJS.ReadableStream | null): void => {
    if (readable === null) {
      return
    }
    const decoder = new StringDecoder('utf8')
    let pending = ''
    const emitLine = (line: string): void => {
      if (!stream.writableEnded) {
        stream.write(redactSensitiveText(line))
      }
    }
    readable.on('data', (chunk: Buffer) => {
      pending += decoder.write(chunk)
      let newlineIndex = pending.indexOf('\n')
      while (newlineIndex >= 0) {
        emitLine(pending.slice(0, newlineIndex + 1))
        pending = pending.slice(newlineIndex + 1)
        newlineIndex = pending.indexOf('\n')
      }
    })
    readable.once('end', () => {
      pending += decoder.end()
      if (pending.length > 0) {
        emitLine(pending)
        pending = ''
      }
    })
  }
  pipeRedactedLines(child.stdout)
  pipeRedactedLines(child.stderr)
}

function parseLastJsonLine(stdout: string, label: string): Record<string, unknown> {
  const lines = stdout
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
  const lastLine = lines.at(-1)
  if (!lastLine) {
    throw new Error(`${label}未输出预期 JSON`)
  }
  const parsed: unknown = JSON.parse(lastLine)
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new Error(`${label}输出的 JSON 结构不符合预期`)
  }
  return parsed as Record<string, unknown>
}

function matchSingleLine(output: string, pattern: RegExp, label: string): string {
  const matched = pattern.exec(output)
  const captured = matched?.[1]?.trim() ?? ''
  if (!captured) {
    throw new Error(`未能从服务器命令输出中解析${label}`)
  }
  return captured
}

export async function startFullstackEnv(options?: StartFullstackEnvOptions): Promise<FullstackEnv> {
  const adminUrl = requireTestPostgresAdminUrl()
  const dbPrefix = resolveDbPrefix(options?.dbPrefix)
  const runId = resolveRunId(options?.runId)
  // 建库前即确定本次运行归属的唯一临时库名并登记清理责任，杜绝建库与清理登记窗口期
  const databaseName = `${dbPrefix}_${randomBytes(6).toString('hex')}`

  mkdirSync(LOGS_DIR, { recursive: true })
  const logTag = `${runId}-${randomBytes(3).toString('hex')}`
  const startWorker = options?.startWorker === true
  const backendLogPath = resolve(LOGS_DIR, `backend-${logTag}.log`)
  const frontendLogPath = resolve(LOGS_DIR, `frontend-${logTag}.log`)
  const workerLogPath = startWorker ? resolve(LOGS_DIR, `worker-${logTag}.log`) : null
  const harnessLogPath = resolve(LOGS_DIR, `harness-${logTag}.log`)
  const harnessLogStream = createWriteStream(harnessLogPath, { flags: 'a' })

  const writeHarnessLog = (message: string): void => {
    if (!harnessLogStream.writableEnded) {
      harnessLogStream.write(`[${new Date().toISOString()}] ${redactSensitiveText(message)}\n`)
    }
  }

  const dbEnv: NodeJS.ProcessEnv = {
    ...process.env,
    [TEST_PG_ADMIN_URL_ENV]: adminUrl,
  }

  let createDbPgid: number | null = null
  let backendPgid: number | null = null
  let workerPgid: number | null = null
  let frontendPgid: number | null = null
  let backendLogStream: WriteStream | null = null
  let workerLogStream: WriteStream | null = null
  let frontendLogStream: WriteStream | null = null
  let stopPromise: Promise<void> | null = null
  let databaseDropped = false
  let syncCleanupRunning = false

  const dropDatabaseAsync = async (): Promise<void> => {
    if (databaseDropped) {
      return
    }
    writeHarnessLog(`开始执行带归属校验的临时库删除：database=${databaseName} run_id=${runId}`)
    const dropResult = await runCommand(
      'uv',
      [
        'run',
        '--directory',
        BACKEND_DIR,
        'python',
        '-m',
        'scripts.e2e_db',
        'drop',
        '--database',
        databaseName,
        '--run-id',
        runId,
      ],
      { cwd: REPO_ROOT, env: dbEnv },
    )
    if (dropResult.exitCode !== 0) {
      const detail = redactSensitiveText(dropResult.stderr.trim() || dropResult.stdout.trim())
      throw new Error(`删除 E2E 临时测试库 ${databaseName} 失败（exit=${String(dropResult.exitCode)}）：${detail}`)
    }
    const cleanupResult = await runCommand(
      'uv',
      [
        'run',
        '--directory',
        BACKEND_DIR,
        'python',
        '-m',
        'scripts.e2e_db',
        'cleanup',
        '--run-id',
        runId,
        '--prefix',
        'zghmvp_e2e_',
      ],
      { cwd: REPO_ROOT, env: dbEnv },
    )
    if (cleanupResult.exitCode !== 0) {
      const detail = redactSensitiveText(cleanupResult.stderr.trim() || cleanupResult.stdout.trim())
      throw new Error(`兜底清理本轮 E2E 冲突/临时库失败（exit=${String(cleanupResult.exitCode)}）：${detail}`)
    }
    databaseDropped = true
    writeHarnessLog(`已完成临时库与关联租户库清理：database=${databaseName} run_id=${runId}`)
  }

  const emergencySyncCleanup = (): void => {
    if (syncCleanupRunning) {
      return
    }
    syncCleanupRunning = true
    try {
      // B2-a：先向建库子进程组发 SIGTERM 等待其走完 CREATE+COMMENT 安全清理边界，超时再升级 SIGKILL
      stopProcessGroupSync(createDbPgid, PROCESS_STOP_TIMEOUT_MS)
      // B2-b：按负进程组 ID（-pgid）终止并确认 Vite/worker/uvicorn 全部子孙进程退出
      stopProcessGroupSync(frontendPgid, 1_500)
      stopProcessGroupSync(workerPgid, 1_500)
      stopProcessGroupSync(backendPgid, 1_500)
      if (!databaseDropped) {
        const dropRes = spawnSync(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'drop',
            '--database',
            databaseName,
            '--run-id',
            runId,
          ],
          { cwd: REPO_ROOT, env: dbEnv, stdio: 'ignore' },
        )
        const cleanupRes = spawnSync(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'cleanup',
            '--run-id',
            runId,
            '--prefix',
            'zghmvp_e2e_',
          ],
          { cwd: REPO_ROOT, env: dbEnv, stdio: 'ignore' },
        )
        if (dropRes.status === 0 && cleanupRes.status === 0) {
          databaseDropped = true
        }
      }
    } finally {
      syncCleanupRunning = false
    }
  }

  const onSigInt = (): void => {
    writeHarnessLog('收到 SIGINT，触发同步紧急清理')
    emergencySyncCleanup()
    process.off('SIGINT', onSigInt)
    process.kill(process.pid, 'SIGINT')
  }
  const onSigTerm = (): void => {
    writeHarnessLog('收到 SIGTERM，触发同步紧急清理')
    emergencySyncCleanup()
    process.off('SIGTERM', onSigTerm)
    process.kill(process.pid, 'SIGTERM')
  }

  const detachCleanupHooks = (): void => {
    process.off('exit', emergencySyncCleanup)
    process.off('SIGINT', onSigInt)
    process.off('SIGTERM', onSigTerm)
  }

  // 在调用建库前即注册清理钩子，且直到全部进程组（-pgid）消失并完成删库后才解除注册
  process.on('exit', emergencySyncCleanup)
  process.on('SIGINT', onSigInt)
  process.on('SIGTERM', onSigTerm)

  const stop = async (): Promise<void> => {
    if (stopPromise !== null) {
      return stopPromise
    }
    stopPromise = (async () => {
      const errors: Error[] = []
      try {
        await stopProcessGroup(createDbPgid, PROCESS_STOP_TIMEOUT_MS)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopProcessGroup(frontendPgid, PROCESS_STOP_TIMEOUT_MS)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopProcessGroup(workerPgid, PROCESS_STOP_TIMEOUT_MS)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopProcessGroup(backendPgid, PROCESS_STOP_TIMEOUT_MS)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }

      if (options?.beforeDropDatabase) {
        await options.beforeDropDatabase()
      }

      try {
        await dropDatabaseAsync()
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }

      if (
        !isProcessGroupAlive(createDbPgid) &&
        !isProcessGroupAlive(frontendPgid) &&
        !isProcessGroupAlive(workerPgid) &&
        !isProcessGroupAlive(backendPgid) &&
        databaseDropped
      ) {
        detachCleanupHooks()
      }

      frontendLogStream?.end()
      workerLogStream?.end()
      backendLogStream?.end()
      harnessLogStream.end()

      if (errors.length > 0) {
        throw new AggregateError(errors, `停止 E2E 环境时发生错误：${errors.map((err) => err.message).join('；')}`)
      }
    })()
    return stopPromise
  }

  try {
    writeHarnessLog(`准备创建临时平台库：database=${databaseName} run_id=${runId}`)
    const createResult = await runCommand(
      'uv',
      [
        'run',
        '--directory',
        BACKEND_DIR,
        'python',
        '-m',
        'scripts.e2e_db',
        'create',
        '--prefix',
        dbPrefix,
        '--run-id',
        runId,
        '--database',
        databaseName,
      ],
      {
        cwd: REPO_ROOT,
        env: dbEnv,
        detached: true,
        onSpawn: (child) => {
          createDbPgid = child.pid ?? null
        },
      },
    )
    if (!isProcessGroupAlive(createDbPgid)) {
      createDbPgid = null
    }

    if (createResult.exitCode !== 0) {
      const detail = redactSensitiveText(createResult.stderr.trim() || createResult.stdout.trim())
      throw new Error(`创建 E2E 临时 PostgreSQL 18 测试库失败（exit=${String(createResult.exitCode)}）：${detail}`)
    }

    const createdPayload = parseCreateDbPayload(createResult.stdout)
    if (createdPayload.database !== databaseName || createdPayload.run_id !== runId) {
      throw new Error(
        `临时库元数据与预期不一致：expected=(${databaseName}, ${runId}) actual=(${createdPayload.database}, ${createdPayload.run_id})`,
      )
    }
    const platformDatabaseUrl = createdPayload.platform_database_url
    const tokenSigningKey = randomBytes(32).toString('hex')

    const backendEnv: NodeJS.ProcessEnv = {
      ...process.env,
      PLATFORM_DATABASE_URL: platformDatabaseUrl,
      TOKEN_SIGNING_KEY: tokenSigningKey,
      APP_ENV: 'test',
    }

    const backendPort = await allocateFreePort('127.0.0.1')
    const frontendPort = await allocateFreePort('localhost')
    const backendURL = `http://127.0.0.1:${String(backendPort)}`
    const baseURL = `http://localhost:${String(frontendPort)}`

    writeHarnessLog(`启动真实 uvicorn 后端：${backendURL}`)
    backendLogStream = createWriteStream(backendLogPath, { flags: 'a' })
    const backendProcess = spawn(
      'uv',
      [
        'run',
        '--directory',
        BACKEND_DIR,
        'uvicorn',
        'app.main:app',
        '--host',
        '127.0.0.1',
        '--port',
        String(backendPort),
      ],
      {
        cwd: REPO_ROOT,
        env: backendEnv,
        detached: true,
        stdio: ['ignore', 'pipe', 'pipe'],
      },
    )
    backendPgid = backendProcess.pid ?? null
    attachProcessLogs(backendProcess, backendLogStream)

    await waitForHealthEndpoint({
      label: '真实 uvicorn 后端',
      url: `${backendURL}/api/v1/health`,
      child: backendProcess,
      logPath: backendLogPath,
      timeoutMs: SERVER_STARTUP_TIMEOUT_MS,
    })

    if (startWorker && workerLogPath !== null) {
      writeHarnessLog('启动真实 Procrastinate worker 进程')
      workerLogStream = createWriteStream(workerLogPath, { flags: 'a' })
      const workerProcess = spawn('uv', ['run', '--directory', BACKEND_DIR, 'python', '-m', 'app.tasks.worker'], {
        cwd: REPO_ROOT,
        env: backendEnv,
        detached: true,
        stdio: ['ignore', 'pipe', 'pipe'],
      })
      workerPgid = workerProcess.pid ?? null
      attachProcessLogs(workerProcess, workerLogStream)

      await waitForWorkerHealth({
        child: workerProcess,
        env: backendEnv,
        logPath: workerLogPath,
        timeoutMs: SERVER_STARTUP_TIMEOUT_MS,
      })
      writeHarnessLog(`真实 Procrastinate worker 已就绪：workerPgid=${String(workerPgid)}`)
    }

    writeHarnessLog(`启动前端 Vite 同源代理服务：${baseURL} -> ${backendURL}`)
    frontendLogStream = createWriteStream(frontendLogPath, { flags: 'a' })
    const frontendProcess = spawn(
      'pnpm',
      ['exec', 'vite', '--host', 'localhost', '--port', String(frontendPort), '--strictPort', '--bypass-lock'],
      {
        cwd: FRONTEND_DIR,
        env: {
          ...process.env,
          VITE_API_PROXY_TARGET: backendURL,
        },
        detached: true,
        stdio: ['ignore', 'pipe', 'pipe'],
      },
    )
    frontendPgid = frontendProcess.pid ?? null
    attachProcessLogs(frontendProcess, frontendLogStream)

    await waitForHealthEndpoint({
      label: '前端 Vite 同源代理服务',
      url: `${baseURL}/api/v1/health`,
      child: frontendProcess,
      logPath: frontendLogPath,
      timeoutMs: SERVER_STARTUP_TIMEOUT_MS,
    })

    if (backendPgid === null || frontendPgid === null || (startWorker && workerPgid === null)) {
      throw new Error('未能获取后端、worker 或前端子进程组 PGID')
    }
    const resolvedBackendPgid = backendPgid
    const resolvedFrontendPgid = frontendPgid
    const resolvedWorkerPgid = workerPgid
    writeHarnessLog(
      `全栈 E2E 环境就绪：baseURL=${baseURL} backendPgid=${String(resolvedBackendPgid)} ` +
        `workerPgid=${String(resolvedWorkerPgid)} frontendPgid=${String(resolvedFrontendPgid)}`,
    )

    return {
      baseURL,
      backendURL,
      databaseName,
      runId,
      backendPid: resolvedBackendPgid,
      frontendPid: resolvedFrontendPgid,
      workerPid: resolvedWorkerPgid,
      backendLogPath,
      frontendLogPath,
      workerLogPath,
      harnessLogPath,
      async createPlatformAdmin(input) {
        const result = await runCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'app.cli',
            'create-platform-admin',
            '--username',
            input.username,
            '--display-name',
            input.displayName,
            '--email',
            input.email,
          ],
          { cwd: REPO_ROOT, env: backendEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`服务器命令 create-platform-admin 执行失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const initialPassword = matchSingleLine(
          result.stdout,
          /初始密码（仅显示一次，首次登录必须修改）：([^\r\n]+)/,
          '初始密码',
        )
        return {
          username: input.username,
          displayName: input.displayName,
          email: input.email,
          initialPassword,
        }
      },
      async resetPlatformAdminPassword(input) {
        const result = await runCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'app.cli',
            'reset-platform-admin-password',
            '--account',
            input.account,
            '--operator',
            input.operator,
            '--reason',
            input.reason,
          ],
          { cwd: REPO_ROOT, env: backendEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(
            `服务器命令 reset-platform-admin-password 执行失败（exit=${String(result.exitCode)}）：${detail}`,
          )
        }
        const username = matchSingleLine(result.stdout, /用户名：([^\r\n]+)/, '用户名')
        const email = matchSingleLine(result.stdout, /邮箱：([^\r\n]+)/, '邮箱')
        const revokedRaw = matchSingleLine(result.stdout, /已撤销活跃会话数：(\d+)/, '已撤销活跃会话数')
        const temporaryPassword = matchSingleLine(
          result.stdout,
          /临时密码（仅显示一次，下次登录必须修改）：([^\r\n]+)/,
          '临时密码',
        )
        return {
          username,
          email,
          revokedSessionCount: Number.parseInt(revokedRaw, 10),
          temporaryPassword,
        }
      },
      async createConflictTenantDatabase(tenantCode) {
        const result = await runCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'create-conflict-tenant-db',
            '--tenant-code',
            tenantCode,
            '--run-id',
            runId,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`预置冲突租户库失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'create-conflict-tenant-db')
        if (typeof parsed.database !== 'string') {
          throw new Error('create-conflict-tenant-db 未返回 database 字段')
        }
        return { database: parsed.database }
      },
      async dropConflictTenantDatabase(tenantCode) {
        const result = await runCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'drop-conflict-tenant-db',
            '--tenant-code',
            tenantCode,
            '--run-id',
            runId,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`删除冲突租户库失败（exit=${String(result.exitCode)}）：${detail}`)
        }
      },
      async inspectTenantDatabase(tenantCode) {
        const result = await runCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'inspect-tenant-db',
            '--tenant-code',
            tenantCode,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`直连核验租户物理库失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'inspect-tenant-db')
        if (typeof parsed.database !== 'string' || typeof parsed.exists !== 'boolean') {
          throw new Error('inspect-tenant-db 返回结构不符合预期')
        }
        return {
          database: parsed.database,
          exists: parsed.exists,
          comment: typeof parsed.comment === 'string' ? parsed.comment : null,
        }
      },
      async inspectPlatformAccount(username) {
        const result = await runCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'inspect-platform-account',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--username',
            username,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`直连核验平台账号失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'inspect-platform-account')
        if (typeof parsed.exists !== 'boolean') {
          throw new Error('inspect-platform-account 返回结构不符合预期')
        }
        return {
          exists: parsed.exists,
          accountId: typeof parsed.account_id === 'string' ? parsed.account_id : null,
          status: typeof parsed.status === 'string' ? parsed.status : null,
        }
      },
      async installStep5FailureTrigger(tenantCode) {
        const result = await runCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'install-step5-fail-trigger',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--tenant-code',
            tenantCode,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`安装第 5 步测试触发器失败（exit=${String(result.exitCode)}）：${detail}`)
        }
      },
      async removeStep5FailureTrigger() {
        const result = await runCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'remove-step5-fail-trigger',
            '--database',
            databaseName,
            '--run-id',
            runId,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`移除第 5 步测试触发器失败（exit=${String(result.exitCode)}）：${detail}`)
        }
      },
      stop,
    }
  } catch (error) {
    writeHarnessLog(`启动全栈 E2E 环境失败，开始自动清理：${error instanceof Error ? error.message : String(error)}`)
    try {
      await stop()
    } catch {
      // 优先抛出主启动异常
    }
    throw error
  }
}
