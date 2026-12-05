import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { createWriteStream, mkdirSync, readFileSync, type WriteStream } from 'node:fs'
import { createServer } from 'node:net'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const SUPPORT_DIR = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(SUPPORT_DIR, '..', '..')
const REPO_ROOT = resolve(FRONTEND_DIR, '..')
const BACKEND_DIR = resolve(REPO_ROOT, 'backend')
const LOGS_DIR = resolve(FRONTEND_DIR, 'test-results', 'e2e-logs')

const TEST_PG_ADMIN_URL_ENV = 'TEST_POSTGRES_ADMIN_URL'
const E2E_RUN_ID_ENV = 'E2E_RUN_ID'
const DEFAULT_DB_PREFIX = 'zghmvp_e2e_slice1'
const DB_PREFIX_PATTERN = /^zghmvp_e2e_[a-z0-9_]{0,24}$/
const RUN_ID_PATTERN = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/
const SERVER_STARTUP_TIMEOUT_MS = 30_000
const HEALTH_POLL_INTERVAL_MS = 150
const PROCESS_STOP_TIMEOUT_MS = 5_000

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

export interface StartFullstackEnvOptions {
  dbPrefix?: string
  runId?: string
  /** 仅用于中断清理韧性测试：在停止子进程后、执行删库前挂起钩子。 */
  beforeDropDatabase?: () => Promise<void>
}

export interface FullstackEnv {
  readonly baseURL: string
  readonly backendURL: string
  readonly databaseName: string
  readonly runId: string
  readonly backendPid: number
  readonly frontendPid: number
  readonly backendLogPath: string
  readonly frontendLogPath: string
  readonly harnessLogPath: string
  createPlatformAdmin: (input: CreatePlatformAdminInput) => Promise<CreatedPlatformAdminCliResult>
  resetPlatformAdminPassword: (input: ResetPlatformAdminPasswordInput) => Promise<ResetPlatformAdminPasswordCliResult>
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
    .replaceAll(/(TOKEN_SIGNING_KEY|PASSWORD|初始密码[^：]*|临时密码[^：]*)[=:：][^\s]+/g, '$1=***')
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

function isProcessAlive(pid: number): boolean {
  try {
    process.kill(pid, 0)
    return true
  } catch (error) {
    return (error as NodeJS.ErrnoException).code !== 'ESRCH'
  }
}

function killProcessGroup(pid: number, signal: NodeJS.Signals): void {
  try {
    process.kill(-pid, signal)
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code
    if (code !== 'ESRCH') {
      try {
        process.kill(pid, signal)
      } catch {
        // 进程已退出时忽略
      }
    }
  }
}

async function stopChildProcess(child: ChildProcess | null): Promise<void> {
  if (child === null || child.pid === undefined) {
    return
  }
  if (child.exitCode !== null || child.signalCode !== null) {
    return
  }

  const pid = child.pid
  await new Promise<void>((resolveStop) => {
    let settled = false
    const finish = () => {
      if (settled) {
        return
      }
      settled = true
      clearTimeout(forceKillTimer)
      resolveStop()
    }

    child.once('exit', finish)
    killProcessGroup(pid, 'SIGTERM')

    const forceKillTimer = setTimeout(() => {
      killProcessGroup(pid, 'SIGKILL')
      finish()
    }, PROCESS_STOP_TIMEOUT_MS)
  })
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

function attachProcessLogs(child: ChildProcess, stream: WriteStream): void {
  child.stdout?.on('data', (chunk: Buffer) => {
    stream.write(redactSensitiveText(chunk.toString('utf8')))
  })
  child.stderr?.on('data', (chunk: Buffer) => {
    stream.write(redactSensitiveText(chunk.toString('utf8')))
  })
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
  const backendLogPath = resolve(LOGS_DIR, `backend-${logTag}.log`)
  const frontendLogPath = resolve(LOGS_DIR, `frontend-${logTag}.log`)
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

  let createDbProcess: ChildProcess | null = null
  let backendProcess: ChildProcess | null = null
  let frontendProcess: ChildProcess | null = null
  let backendLogStream: WriteStream | null = null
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
    databaseDropped = true
    writeHarnessLog(`已完成临时库删除：database=${databaseName} run_id=${runId}`)
  }

  const emergencySyncCleanup = (): void => {
    if (syncCleanupRunning) {
      return
    }
    syncCleanupRunning = true
    try {
      if (createDbProcess?.pid !== undefined && isProcessAlive(createDbProcess.pid)) {
        killProcessGroup(createDbProcess.pid, 'SIGKILL')
      }
      if (frontendProcess?.pid !== undefined && isProcessAlive(frontendProcess.pid)) {
        killProcessGroup(frontendProcess.pid, 'SIGKILL')
      }
      if (backendProcess?.pid !== undefined && isProcessAlive(backendProcess.pid)) {
        killProcessGroup(backendProcess.pid, 'SIGKILL')
      }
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

  // 在调用建库前即注册清理钩子，且直到子进程组退出并删库完成后才解除注册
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
        await stopChildProcess(createDbProcess)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopChildProcess(frontendProcess)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopChildProcess(backendProcess)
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

      const frontendAlive = frontendProcess?.pid !== undefined && isProcessAlive(frontendProcess.pid)
      const backendAlive = backendProcess?.pid !== undefined && isProcessAlive(backendProcess.pid)
      if (!frontendAlive && !backendAlive && databaseDropped) {
        detachCleanupHooks()
      }

      frontendLogStream?.end()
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
          createDbProcess = child
        },
      },
    )
    createDbProcess = null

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
    backendProcess = spawn(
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
    attachProcessLogs(backendProcess, backendLogStream)

    await waitForHealthEndpoint({
      label: '真实 uvicorn 后端',
      url: `${backendURL}/api/v1/health`,
      child: backendProcess,
      logPath: backendLogPath,
      timeoutMs: SERVER_STARTUP_TIMEOUT_MS,
    })

    writeHarnessLog(`启动前端 Vite 同源代理服务：${baseURL} -> ${backendURL}`)
    frontendLogStream = createWriteStream(frontendLogPath, { flags: 'a' })
    frontendProcess = spawn(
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
    attachProcessLogs(frontendProcess, frontendLogStream)

    await waitForHealthEndpoint({
      label: '前端 Vite 同源代理服务',
      url: `${baseURL}/api/v1/health`,
      child: frontendProcess,
      logPath: frontendLogPath,
      timeoutMs: SERVER_STARTUP_TIMEOUT_MS,
    })

    const backendPid = backendProcess.pid
    const frontendPid = frontendProcess.pid
    if (backendPid === undefined || frontendPid === undefined) {
      throw new Error('未能获取后端或前端子进程 PID')
    }
    writeHarnessLog(
      `全栈 E2E 环境就绪：baseURL=${baseURL} backendPid=${String(backendPid)} frontendPid=${String(frontendPid)}`,
    )

    return {
      baseURL,
      backendURL,
      databaseName,
      runId,
      backendPid,
      frontendPid,
      backendLogPath,
      frontendLogPath,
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
