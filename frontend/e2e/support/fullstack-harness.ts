import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import {
  createWriteStream,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  type WriteStream,
} from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { StringDecoder } from 'node:string_decoder'
import { fileURLToPath } from 'node:url'

import { startOnBoundPort } from './bound-service.ts'
import { warmViteModuleGraph } from './vite-warmup.ts'

const SUPPORT_DIR = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(SUPPORT_DIR, '..', '..')
const REPO_ROOT = resolve(FRONTEND_DIR, '..')
const BACKEND_DIR = resolve(REPO_ROOT, 'backend')
const LOGS_DIR = resolve(FRONTEND_DIR, 'e2e-diagnostics', 'logs')
const VITE_E2E_CACHE_PARENT = resolve(FRONTEND_DIR, 'node_modules', '.vite-e2e')

const TEST_PG_ADMIN_URL_ENV = 'TEST_POSTGRES_ADMIN_URL'
const E2E_RUN_ID_ENV = 'E2E_RUN_ID'
const DEFAULT_DB_PREFIX = 'zghmvp_e2e_platform_auth'
const DB_PREFIX_PATTERN = /^zghmvp_e2e_[a-z0-9_]{0,24}$/
const RUN_ID_PATTERN = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/
const SERVER_STARTUP_TIMEOUT_MS = 30_000
const HEALTH_POLL_INTERVAL_MS = 150
const PROCESS_STOP_TIMEOUT_MS = 5_000
const PROCESS_POLL_INTERVAL_MS = 50
const SIGKILL_WAIT_TIMEOUT_MS = 1_500
const HELPER_CLOSE_GRACE_MS = 200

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

export interface ApproveHighRiskCliInput {
  approvalId: string
  operator: string
  reason: string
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

export interface PlatformSecretInspection {
  exists: boolean
  hasValueJson: boolean
  hasCiphertext: boolean
  ciphertextLen: number
  last4: string | null
  plaintextInConfigRow: boolean
  auditEventCount: number
  plaintextInAudit: boolean
}

export interface ProcessGroupControlOps {
  isAlive?: (pgid: number | null | undefined) => boolean
  sendSignal?: (pgid: number, signal: NodeJS.Signals) => void
  graceTimeoutMs?: number
  sigkillWaitTimeoutMs?: number
}

export interface StartFullstackEnvOptions {
  dbPrefix?: string
  runId?: string
  /** 是否同时拉起真实 Procrastinate worker 进程（租户开通及后续异步任务场景启用）。 */
  startWorker?: boolean
  /** 是否同时拉起第二个共享同一平台库的真实 uvicorn 实例及对应 Vite 代理（跨实例刷新场景启用）。 */
  startSecondaryBackend?: boolean
  /** 是否拉起本地回环模拟 AI 供应商（mock_ai_provider.py --capture）并以 development 环境启用 dev_local（AI 能力场景专用，绝不读取 .env.local）。 */
  startMockAiProvider?: boolean
  /** 是否在交给用例前预热前端整张模块图（默认开启）；不打开浏览器页面的进程组清理探针可关闭。 */
  warmFrontend?: boolean
  /** 仅用于中断清理韧性测试：在停止子进程组后、执行删库前挂起钩子。 */
  beforeDropDatabase?: () => Promise<void>
  /** 仅用于进程组清理韧性测试：覆盖底层进程组信号发送或存活探针。 */
  processOps?: ProcessGroupControlOps
}

export interface AiConversationStateInspection {
  conversationExists: boolean
  deletedAt: string | null
  messageCount: number
  modelCallCount: number
  confirmationCount: number
}

export interface AiAuditEventInspection {
  found: boolean
  action: string | null
  viaAi: boolean
  confirmationId: string | null
}

export interface OrgAuthGoldenSeedResult {
  adminUsername: string
  alphaTenantId: string
  alphaCode: string
  alphaName: string
  betaTenantId: string
  betaCode: string
  betaName: string
  zmEmployeeId: string
  zmSales1AssignmentId: string
  initialPasswords: Record<string, string>
}

export interface AuditorSeedResult {
  username: string
  displayName: string
  employeeNo: string
  employeeId: string
  initialPassword: string
}

export interface PlatformSessionsInspection {
  total: number
  activeCount: number
  revokedCount: number
  latestStatus: string | null
}

export interface RetentionFixtureResult {
  platformOldPartition: string
  platformKeepPartition: string
  tenantOpsOldPartition: string
  tenantOpsKeepPartition: string
  tenantAccessOldPartition: string
  tenantAccessKeepPartition: string
  expiredExportFileId: string
  expiredExportDiskPath: string
  staleStagedFileId: string
  staleStagedDiskPath: string
  usedBytesBefore: number
}

export interface RetentionStateInspection {
  platformPartitions: Record<string, boolean>
  tenantPartitions: Record<string, boolean>
  fileStatuses: Record<string, string | null>
  diskExists: Record<string, boolean>
  usedBytes: number
}

export interface XlsxWatermarkInspection {
  sheetTitle: string
  headerText: string
  footerText: string
  firstRowValues: string[]
  rowCount: number
}

export interface FullstackEnv {
  readonly baseURL: string
  readonly backendURL: string
  readonly secondaryBaseURL: string | null
  readonly secondaryBackendURL: string | null
  readonly mockAiProviderURL: string | null
  readonly mockAiCapturePath: string | null
  readonly databaseName: string
  readonly runId: string
  readonly backendPid: number
  readonly secondaryBackendPid: number | null
  readonly frontendPid: number
  readonly secondaryFrontendPid: number | null
  readonly workerPid: number | null
  readonly mockAiProviderPid: number | null
  readonly backendLogPath: string
  readonly secondaryBackendLogPath: string | null
  readonly frontendLogPath: string
  readonly secondaryFrontendLogPath: string | null
  readonly workerLogPath: string | null
  readonly mockAiProviderLogPath: string | null
  readonly harnessLogPath: string
  createPlatformAdmin: (input: CreatePlatformAdminInput) => Promise<CreatedPlatformAdminCliResult>
  resetPlatformAdminPassword: (input: ResetPlatformAdminPasswordInput) => Promise<ResetPlatformAdminPasswordCliResult>
  approveHighRiskByCli: (input: ApproveHighRiskCliInput) => Promise<CommandOutput>
  createConflictTenantDatabase: (tenantCode: string) => Promise<{ database: string }>
  dropConflictTenantDatabase: (tenantCode: string) => Promise<void>
  inspectTenantDatabase: (tenantCode: string) => Promise<TenantDatabaseInspection>
  inspectPlatformAccount: (username: string) => Promise<PlatformAccountInspection>
  inspectPlatformSecret: (input: { key: string; forbiddenPlaintext: string }) => Promise<PlatformSecretInspection>
  installStep5FailureTrigger: (tenantCode: string) => Promise<void>
  removeStep5FailureTrigger: () => Promise<void>
  seedOrgAuthGoldenSample: (input: { alphaCode: string; betaCode: string }) => Promise<OrgAuthGoldenSeedResult>
  seedOrgAuthBulkEmployees: (input: { tenantCode: string; departmentName?: string; count?: number }) => Promise<number>
  seedAuditorSample: (tenantCode: string) => Promise<AuditorSeedResult>
  inspectPlatformSessions: (username: string) => Promise<PlatformSessionsInspection>
  installExportTechFailTrigger: (tenantCode: string) => Promise<void>
  removeExportTechFailTrigger: (tenantCode: string) => Promise<void>
  installExportPermRevokeTrigger: (tenantCode: string) => Promise<void>
  removeExportPermRevokeTrigger: (tenantCode: string) => Promise<void>
  prepareRetentionFixture: (tenantCode: string) => Promise<RetentionFixtureResult>
  inspectRetentionState: (input: {
    tenantCode: string
    platformPartitions: readonly string[]
    tenantPartitions: readonly string[]
    fileIds: readonly string[]
    diskPaths: readonly string[]
  }) => Promise<RetentionStateInspection>
  runRetentionCli: (input: { platform?: boolean; tenantCode?: string }) => Promise<CommandOutput>
  inspectXlsxWatermark: (filePath: string) => Promise<XlsxWatermarkInspection>
  inspectAiConversationState: (input: {
    tenantCode: string
    conversationId: string
  }) => Promise<AiConversationStateInspection>
  inspectAiAuditEvent: (input: { tenantCode: string; targetId: string }) => Promise<AiAuditEventInspection>
  /** 仅用于进程组清理韧性回归测试：经同一受追踪辅助进程组通道运行内联 Node 脚本。 */
  runTrackedHelperScript: (nodeScript: string) => Promise<CommandOutput>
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
    .replaceAll(/(TOKEN_SIGNING_KEY|CONFIG_ENCRYPTION_KEY|PASSWORD)\s*[=:]\s*[^\s]+/gi, '$1=***')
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

// 运行标识结构 <root>[-w<N>][-probe-<tag>]（与 backend/scripts/e2e_db.py 的 parse_run_scope 一致）：
// 根标识不得含 w<数字> 或 probe 段，否则另一轮的根标识可能与本轮的 worker 标识相交
const RESERVED_RUN_ID_SEGMENT_PATTERN = /(?:^|-)(?:w\d+|probe)(?=-|$)/

/**
 * 并行 Playwright worker 内把运行标识细分为 `<base>-w<TEST_WORKER_INDEX>`：环境拆除与 resilience 用例按运行标识
 * 执行的 cleanup / assert-clean 只作用于本 worker，不会删掉或看到其他 worker 正在用的临时库；
 * `e2e_db` 在归属标记里显式记录根运行与 worker，CI 级按 E2E_RUN_ID 的兜底清理仍覆盖全部 worker。
 * 不在 Playwright worker 中（如独立探针进程）时原样返回。
 */
export function resolveWorkerScopedRunId(baseRunId: string): string {
  if (RESERVED_RUN_ID_SEGMENT_PATTERN.test(baseRunId)) {
    throw new Error(`E2E 基准运行标识不得含 w<数字> 或 probe 段（保留给 worker 与探针）：${baseRunId}`)
  }
  const workerIndex = process.env.TEST_WORKER_INDEX
  if (workerIndex === undefined) {
    return baseRunId
  }
  if (!/^\d+$/.test(workerIndex)) {
    throw new Error(`无效的 TEST_WORKER_INDEX：${workerIndex}`)
  }
  const scoped = `${baseRunId}-w${workerIndex}`
  if (!RUN_ID_PATTERN.test(scoped)) {
    throw new Error(`E2E run_id 加 worker 后缀后不合法：${scoped}（基准运行标识须留出后缀长度，总长不超过 64 位）`)
  }
  return scoped
}

function resolveRunId(rawRunId?: string): string {
  const candidate =
    rawRunId?.trim() ||
    resolveWorkerScopedRunId(process.env[E2E_RUN_ID_ENV]?.trim() || `local-${randomBytes(6).toString('hex')}`)
  if (!RUN_ID_PATTERN.test(candidate)) {
    throw new Error(`无效的 E2E run_id：${candidate}（须为 1–64 位，以字母或数字开头，仅允许字母、数字、.、_、-）`)
  }
  return candidate
}

function sleepSync(ms: number): void {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms)
}

function runCommand(
  command: string,
  args: readonly string[],
  options: {
    cwd: string
    env: NodeJS.ProcessEnv
    detached?: boolean
    onSpawn?: (child: ChildProcess, forceDetach: (reason: Error) => void) => void
  },
): Promise<CommandOutput> {
  return new Promise((resolveOutput, rejectOutput) => {
    let settled = false
    const child = spawn(command, args, {
      cwd: options.cwd,
      env: options.env,
      detached: options.detached ?? false,
      stdio: ['ignore', 'pipe', 'pipe'],
    })

    const forceDetach = (reason: Error): void => {
      child.stdout.destroy()
      child.stderr.destroy()
      child.unref()
      if (!settled) {
        settled = true
        rejectOutput(reason)
      }
    }
    options.onSpawn?.(child, forceDetach)

    const stdoutChunks: Buffer[] = []
    const stderrChunks: Buffer[] = []

    child.stdout.on('error', () => {})
    child.stderr.on('error', () => {})
    child.stdout.on('data', (chunk: Buffer) => {
      stdoutChunks.push(chunk)
    })
    child.stderr.on('data', (chunk: Buffer) => {
      stderrChunks.push(chunk)
    })
    child.once('error', (err) => {
      if (!settled) {
        settled = true
        rejectOutput(err)
      }
    })
    child.once('close', (code) => {
      if (!settled) {
        settled = true
        resolveOutput({
          exitCode: code ?? 1,
          stdout: Buffer.concat(stdoutChunks).toString('utf8'),
          stderr: Buffer.concat(stderrChunks).toString('utf8'),
        })
      }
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

/** 异步优雅终止整个进程组（先 SIGTERM 等待全组 -pgid 消失，超时再升级 SIGKILL 并强制校验返回 ESRCH）。 */
export async function stopProcessGroup(
  pgid: number | null | undefined,
  graceTimeoutMs: number = PROCESS_STOP_TIMEOUT_MS,
  ops?: ProcessGroupControlOps,
): Promise<void> {
  const checkAlive = ops?.isAlive ?? isProcessGroupAlive
  const sendSig = ops?.sendSignal ?? signalProcessGroup
  const effectiveGraceMs = ops?.graceTimeoutMs ?? graceTimeoutMs
  const killWaitMs = ops?.sigkillWaitTimeoutMs ?? SIGKILL_WAIT_TIMEOUT_MS

  if (pgid === null || pgid === undefined || pgid <= 0 || !checkAlive(pgid)) {
    return
  }

  sendSig(pgid, 'SIGTERM')
  const graceDeadline = Date.now() + effectiveGraceMs
  while (Date.now() < graceDeadline) {
    if (!checkAlive(pgid)) {
      return
    }
    await new Promise<void>((resolveDelay) => {
      setTimeout(resolveDelay, PROCESS_POLL_INTERVAL_MS)
    })
  }

  if (!checkAlive(pgid)) {
    return
  }
  sendSig(pgid, 'SIGKILL')
  const killDeadline = Date.now() + killWaitMs
  while (Date.now() < killDeadline) {
    if (!checkAlive(pgid)) {
      return
    }
    await new Promise<void>((resolveDelay) => {
      setTimeout(resolveDelay, PROCESS_POLL_INTERVAL_MS)
    })
  }

  if (checkAlive(pgid)) {
    throw new Error(`进程组 -${String(pgid)} 在发送 SIGKILL 并等待 ${String(killWaitMs)}ms 后仍存活（未返回 ESRCH）`)
  }
}

function isProcessGroupAliveSync(pgid: number | null | undefined): boolean {
  if (!isProcessGroupAlive(pgid)) {
    return false
  }
  // 同步清理期间当前 Node 事件循环被阻塞、尚未调用 waitpid 回收直系组长僵尸（Z 态）时，
  // kill(-pgid, 0) 仍返回 0；通过 ps 核对进程组内是否仍有非 Z 态存活进程，仅确见僵尸且零存活成员时视为已退出。
  const psRes = spawnSync('ps', ['-ax', '-o', 'pid=,pgid=,stat='], { encoding: 'utf8' })
  if (psRes.status !== 0) {
    return true
  }
  let sawZombieInGroup = false
  for (const rawLine of psRes.stdout.split(/\r?\n/)) {
    const parts = rawLine.trim().split(/\s+/)
    if (parts.length < 3) {
      continue
    }
    const linePgid = Number.parseInt(parts[1] ?? '', 10)
    const stat = parts[2] ?? ''
    if (linePgid !== pgid) {
      continue
    }
    if (stat.startsWith('Z')) {
      sawZombieInGroup = true
    } else {
      return true
    }
  }
  if (sawZombieInGroup) {
    return false
  }
  return isProcessGroupAlive(pgid)
}

/** 同步优雅终止整个进程组（供信号/退出紧急清理路径使用：无视组长 exitCode 始终对 -pgid 发信号并核验零非僵尸残留）。 */
export function stopProcessGroupSync(
  pgid: number | null | undefined,
  graceTimeoutMs: number = PROCESS_STOP_TIMEOUT_MS,
  ops?: ProcessGroupControlOps,
): void {
  const checkAlive = ops?.isAlive ?? isProcessGroupAliveSync
  const sendSig = ops?.sendSignal ?? signalProcessGroup
  const effectiveGraceMs = ops?.graceTimeoutMs ?? graceTimeoutMs
  const killWaitMs = ops?.sigkillWaitTimeoutMs ?? SIGKILL_WAIT_TIMEOUT_MS

  if (pgid === null || pgid === undefined || pgid <= 0 || !checkAlive(pgid)) {
    return
  }

  sendSig(pgid, 'SIGTERM')
  const graceDeadline = Date.now() + effectiveGraceMs
  while (Date.now() < graceDeadline) {
    if (!checkAlive(pgid)) {
      return
    }
    sleepSync(PROCESS_POLL_INTERVAL_MS)
  }

  if (!checkAlive(pgid)) {
    return
  }
  sendSig(pgid, 'SIGKILL')
  const killDeadline = Date.now() + killWaitMs
  while (Date.now() < killDeadline) {
    if (!checkAlive(pgid)) {
      return
    }
    sleepSync(PROCESS_POLL_INTERVAL_MS)
  }

  if (checkAlive(pgid)) {
    throw new Error(`进程组 -${String(pgid)} 在发送 SIGKILL 并等待 ${String(killWaitMs)}ms 后仍存活（未返回 ESRCH）`)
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
  runProbe: (
    command: string,
    args: readonly string[],
    cmdOptions: { cwd: string; env: NodeJS.ProcessEnv },
  ) => Promise<CommandOutput>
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

    const probe = await params.runProbe(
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

// 进程被 SIGKILL（如 B2-b 探针）时来不及删除自己的 Vite 缓存目录；任何一轮都不会跑满一天，按修改时间清掉陈旧目录
const STALE_VITE_CACHE_MS = 24 * 60 * 60 * 1000

function sweepStaleViteCacheDirs(): void {
  const now = Date.now()
  for (const entry of readdirSync(VITE_E2E_CACHE_PARENT)) {
    const entryPath = join(VITE_E2E_CACHE_PARENT, entry)
    // 并发的另一轮可能刚删掉它
    const stats = statSync(entryPath, { throwIfNoEntry: false })
    if (stats !== undefined && now - stats.mtimeMs > STALE_VITE_CACHE_MS) {
      rmSync(entryPath, { recursive: true, force: true })
    }
  }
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
  const startSecondaryBackend = options?.startSecondaryBackend === true
  const startMockAiProvider = options?.startMockAiProvider === true
  const backendLogPath = resolve(LOGS_DIR, `backend-${logTag}.log`)
  const secondaryBackendLogPath = startSecondaryBackend ? resolve(LOGS_DIR, `backend-secondary-${logTag}.log`) : null
  const frontendLogPath = resolve(LOGS_DIR, `frontend-${logTag}.log`)
  const secondaryFrontendLogPath = startSecondaryBackend ? resolve(LOGS_DIR, `frontend-secondary-${logTag}.log`) : null
  const workerLogPath = startWorker ? resolve(LOGS_DIR, `worker-${logTag}.log`) : null
  const mockAiProviderLogPath = startMockAiProvider ? resolve(LOGS_DIR, `mock-ai-provider-${logTag}.log`) : null
  const mockAiCapturePath = startMockAiProvider ? resolve(LOGS_DIR, `mock-ai-capture-${logTag}.jsonl`) : null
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

  const processOps = options?.processOps
  const checkGroupAlive = processOps?.isAlive ?? isProcessGroupAlive

  interface TrackedHelperEntry {
    child: ChildProcess
    promise: Promise<CommandOutput>
    forceDetach: (reason: Error) => void
  }

  let createDbPgid: number | null = null
  let backendPgid: number | null = null
  let secondaryBackendPgid: number | null = null
  let workerPgid: number | null = null
  let mockAiProviderPgid: number | null = null
  let frontendPgid: number | null = null
  let secondaryFrontendPgid: number | null = null
  const activeHelpers = new Map<number, TrackedHelperEntry>()
  const activeHelperPromises = new Set<Promise<CommandOutput>>()
  let backendLogStream: WriteStream | null = null
  let secondaryBackendLogStream: WriteStream | null = null
  let workerLogStream: WriteStream | null = null
  let mockAiProviderLogStream: WriteStream | null = null
  let frontendLogStream: WriteStream | null = null
  let secondaryFrontendLogStream: WriteStream | null = null
  let stopPromise: Promise<void> | null = null
  let databaseDropped = false
  let syncCleanupRunning = false
  const storageDir = mkdtempSync(join(tmpdir(), `zghmvp-e2e-storage-${runId}-`))
  // 每个 Vite 实例独立的依赖预构建缓存目录（见 vite.config.ts 的 E2E_VITE_CACHE_DIR）。必须放在 node_modules 下：
  // React Compiler 的 Babel 转换按 node_modules 路径排除第三方代码，放到别处会把预构建的依赖也编译掉、打乱其 Hook 顺序
  mkdirSync(VITE_E2E_CACHE_PARENT, { recursive: true })
  sweepStaleViteCacheDirs()
  const viteCacheRoot = mkdtempSync(join(VITE_E2E_CACHE_PARENT, `${runId}-`))

  const runHelperCommand = (
    command: string,
    args: readonly string[],
    cmdOptions: { cwd: string; env: NodeJS.ProcessEnv },
  ): Promise<CommandOutput> => {
    const spawnCapture: {
      pgid: number | null
      child: ChildProcess | null
      forceDetach: ((reason: Error) => void) | null
    } = {
      pgid: null,
      child: null,
      forceDetach: null,
    }
    const promise = runCommand(command, args, {
      cwd: cmdOptions.cwd,
      env: cmdOptions.env,
      detached: true,
      onSpawn: (child, forceDetach) => {
        spawnCapture.child = child
        spawnCapture.forceDetach = forceDetach
        if (child.pid !== undefined) {
          spawnCapture.pgid = child.pid
        }
      },
    }).finally(() => {
      activeHelperPromises.delete(promise)
      if (spawnCapture.pgid !== null && !checkGroupAlive(spawnCapture.pgid)) {
        activeHelpers.delete(spawnCapture.pgid)
      }
    })
    activeHelperPromises.add(promise)
    if (spawnCapture.pgid !== null && spawnCapture.child !== null && spawnCapture.forceDetach !== null) {
      activeHelpers.set(spawnCapture.pgid, {
        child: spawnCapture.child,
        promise,
        forceDetach: spawnCapture.forceDetach,
      })
    }
    return promise
  }

  const stopTrackedHelpersAsync = async (errors: Error[]): Promise<void> => {
    for (const [helperPgid, entry] of [...activeHelpers.entries()]) {
      try {
        await stopProcessGroup(helperPgid, PROCESS_STOP_TIMEOUT_MS, processOps)
        activeHelpers.delete(helperPgid)
      } catch (error) {
        const errObj = error instanceof Error ? error : new Error(String(error))
        errors.push(errObj)
        // R2-B4：进程组终止超时或失败时立即销毁 stdio 流、unref 并以失败错误结算，最多等待有界短暂宽限，绝不在未关闭管道上无限挂起
        void entry.promise.catch(() => undefined)
        const closeEventPromise = new Promise<void>((resolveClose) => {
          if (entry.child.exitCode !== null || entry.child.signalCode !== null) {
            resolveClose()
            return
          }
          entry.child.once('close', () => {
            resolveClose()
          })
        })
        entry.child.stdin?.destroy()
        entry.forceDetach(errObj)
        await Promise.race([
          closeEventPromise,
          new Promise<void>((resolveGrace) => {
            setTimeout(resolveGrace, HELPER_CLOSE_GRACE_MS)
          }),
        ])
      }
    }
    if (activeHelperPromises.size > 0) {
      await Promise.race([
        Promise.allSettled([...activeHelperPromises]),
        new Promise<void>((resolveGrace) => {
          setTimeout(resolveGrace, HELPER_CLOSE_GRACE_MS)
        }),
      ])
    }
  }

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
    const survivorErrors: Error[] = []
    const tryStopSync = (pgid: number | null, timeoutMs: number): void => {
      try {
        stopProcessGroupSync(pgid, timeoutMs, processOps)
      } catch (error) {
        survivorErrors.push(error instanceof Error ? error : new Error(String(error)))
      }
    }
    const checkSyncAlive = processOps?.isAlive ?? isProcessGroupAliveSync
    try {
      // B1-3 & R2-B4：先终止所有在途辅助子进程组并关闭管道句柄，等待其走完信号延迟自清边界后再执行最终删库
      for (const [helperPgid, entry] of [...activeHelpers.entries()]) {
        tryStopSync(helperPgid, PROCESS_STOP_TIMEOUT_MS)
        entry.child.stdin?.destroy()
        entry.child.stdout?.destroy()
        entry.child.stderr?.destroy()
        entry.child.unref()
        if (!checkSyncAlive(helperPgid)) {
          activeHelpers.delete(helperPgid)
        }
      }
      // B2-a：先向建库子进程组发 SIGTERM 等待其走完 CREATE+COMMENT 安全清理边界，超时再升级 SIGKILL
      tryStopSync(createDbPgid, PROCESS_STOP_TIMEOUT_MS)
      // B2-b & B4：按负进程组 ID（-pgid）终止并校验 Vite/worker/uvicorn 全部子孙进程返回 ESRCH
      tryStopSync(secondaryFrontendPgid, 1_500)
      tryStopSync(frontendPgid, 1_500)
      tryStopSync(workerPgid, 1_500)
      tryStopSync(mockAiProviderPgid, 1_500)
      tryStopSync(secondaryBackendPgid, 1_500)
      tryStopSync(backendPgid, 1_500)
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
      rmSync(storageDir, { recursive: true, force: true })
      rmSync(viteCacheRoot, { recursive: true, force: true })
      if (survivorErrors.length > 0) {
        const summary = survivorErrors.map((err) => err.message).join('；')
        writeHarnessLog(`紧急清理发现未退出的残留进程组：${summary}`)
        process.stderr.write(`[fullstack-harness] 紧急清理发现未退出的残留进程组：${summary}\n`)
        process.exitCode = 1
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
      await stopTrackedHelpersAsync(errors)
      try {
        await stopProcessGroup(createDbPgid, PROCESS_STOP_TIMEOUT_MS, processOps)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopProcessGroup(secondaryFrontendPgid, PROCESS_STOP_TIMEOUT_MS, processOps)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopProcessGroup(frontendPgid, PROCESS_STOP_TIMEOUT_MS, processOps)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopProcessGroup(workerPgid, PROCESS_STOP_TIMEOUT_MS, processOps)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopProcessGroup(mockAiProviderPgid, PROCESS_STOP_TIMEOUT_MS, processOps)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopProcessGroup(secondaryBackendPgid, PROCESS_STOP_TIMEOUT_MS, processOps)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      try {
        await stopProcessGroup(backendPgid, PROCESS_STOP_TIMEOUT_MS, processOps)
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }

      if (options?.beforeDropDatabase) {
        await options.beforeDropDatabase()
      }

      await stopTrackedHelpersAsync(errors)

      try {
        await dropDatabaseAsync()
      } catch (error) {
        errors.push(error instanceof Error ? error : new Error(String(error)))
      }
      rmSync(storageDir, { recursive: true, force: true })
      rmSync(viteCacheRoot, { recursive: true, force: true })

      if (
        !checkGroupAlive(createDbPgid) &&
        !checkGroupAlive(secondaryFrontendPgid) &&
        !checkGroupAlive(frontendPgid) &&
        !checkGroupAlive(workerPgid) &&
        !checkGroupAlive(mockAiProviderPgid) &&
        !checkGroupAlive(secondaryBackendPgid) &&
        !checkGroupAlive(backendPgid) &&
        [...activeHelpers.keys()].every((pgid) => !checkGroupAlive(pgid)) &&
        databaseDropped
      ) {
        detachCleanupHooks()
      }

      secondaryFrontendLogStream?.end()
      frontendLogStream?.end()
      workerLogStream?.end()
      mockAiProviderLogStream?.end()
      secondaryBackendLogStream?.end()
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
    const configEncryptionKey = randomBytes(32).toString('base64url')

    const backendEnv: NodeJS.ProcessEnv = {
      ...process.env,
      PLATFORM_DATABASE_URL: platformDatabaseUrl,
      MIGRATION_DATABASE_URL: platformDatabaseUrl,
      TOKEN_SIGNING_KEY: tokenSigningKey,
      CONFIG_ENCRYPTION_KEY: configEncryptionKey,
      APP_ENV: startMockAiProvider ? 'development' : 'test',
      FILE_STORAGE_ROOT: storageDir,
      FILE_DELIVERY_MODE: 'direct',
    }

    // 端口以实际绑定为准：子进程绑定失败或健康检查由他人服务应答时换端口重试（见 bound-service.ts）
    const startHttpService = async (params: {
      label: string
      host: '127.0.0.1' | 'localhost'
      healthPath: string
      logPath: string
      logStream: WriteStream
      spawnOnPort: (port: number) => ChildProcess
      onSpawn: (pgid: number | null) => void
    }): Promise<{ url: string; pgid: number }> => {
      const { port, child } = await startOnBoundPort({
        label: params.label,
        host: params.host,
        spawnOnPort: (candidatePort) => {
          const child = params.spawnOnPort(candidatePort)
          params.onSpawn(child.pid ?? null)
          attachProcessLogs(child, params.logStream)
          return child
        },
        waitReady: (child, candidatePort) =>
          waitForHealthEndpoint({
            label: params.label,
            url: `http://${params.host}:${String(candidatePort)}${params.healthPath}`,
            child,
            logPath: params.logPath,
            timeoutMs: SERVER_STARTUP_TIMEOUT_MS,
          }),
        stopAttempt: async (child) => {
          await stopProcessGroup(child.pid ?? null, PROCESS_STOP_TIMEOUT_MS, processOps)
        },
        onRetry: writeHarnessLog,
      })
      // startOnBoundPort 只在拿到进程号并核验端口归属后返回
      return { url: `http://${params.host}:${String(port)}`, pgid: child.pid as number }
    }

    const spawnUvicorn = (port: number): ChildProcess =>
      spawn(
        'uv',
        ['run', '--directory', BACKEND_DIR, 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)],
        {
          cwd: REPO_ROOT,
          env: backendEnv,
          detached: true,
          stdio: ['ignore', 'pipe', 'pipe'],
        },
      )

    const spawnVite = (port: number, apiProxyTarget: string, cacheName: string): ChildProcess =>
      spawn('pnpm', ['exec', 'vite', '--host', 'localhost', '--port', String(port), '--strictPort', '--bypass-lock'], {
        cwd: FRONTEND_DIR,
        env: {
          ...process.env,
          VITE_API_PROXY_TARGET: apiProxyTarget,
          E2E_VITE_CACHE_DIR: join(viteCacheRoot, cacheName),
        },
        detached: true,
        stdio: ['ignore', 'pipe', 'pipe'],
      })

    const warmFrontend = async (label: string, url: string): Promise<void> => {
      if (options?.warmFrontend === false) {
        return
      }
      const warmed = await warmViteModuleGraph(url)
      writeHarnessLog(`${label}模块图已预热：${String(warmed.modules)} 个模块，用时 ${String(warmed.elapsedMs)}ms`)
    }

    writeHarnessLog('启动真实 uvicorn 后端')
    backendLogStream = createWriteStream(backendLogPath, { flags: 'a' })
    const backend = await startHttpService({
      label: '真实 uvicorn 后端',
      host: '127.0.0.1',
      healthPath: '/api/v1/health',
      logPath: backendLogPath,
      logStream: backendLogStream,
      spawnOnPort: spawnUvicorn,
      onSpawn: (pgid) => {
        backendPgid = pgid
      },
    })
    backendPgid = backend.pgid
    const backendURL = backend.url
    writeHarnessLog(`真实 uvicorn 后端已就绪：${backendURL}`)

    let secondaryBackendURL: string | null = null
    let secondaryBaseURL: string | null = null

    if (startSecondaryBackend && secondaryBackendLogPath !== null && secondaryFrontendLogPath !== null) {
      writeHarnessLog('启动第二个真实 uvicorn 后端实例（共享同一平台库）')
      secondaryBackendLogStream = createWriteStream(secondaryBackendLogPath, { flags: 'a' })
      const secondaryBackend = await startHttpService({
        label: '第二真实 uvicorn 后端实例',
        host: '127.0.0.1',
        healthPath: '/api/v1/health',
        logPath: secondaryBackendLogPath,
        logStream: secondaryBackendLogStream,
        spawnOnPort: spawnUvicorn,
        onSpawn: (pgid) => {
          secondaryBackendPgid = pgid
        },
      })
      secondaryBackendPgid = secondaryBackend.pgid
      const resolvedSecondaryBackendURL = secondaryBackend.url
      secondaryBackendURL = resolvedSecondaryBackendURL

      writeHarnessLog(`启动第二个前端 Vite 同源代理服务 -> ${resolvedSecondaryBackendURL}`)
      secondaryFrontendLogStream = createWriteStream(secondaryFrontendLogPath, { flags: 'a' })
      const secondaryFrontend = await startHttpService({
        label: '第二前端 Vite 同源代理服务',
        host: 'localhost',
        healthPath: '/api/v1/health',
        logPath: secondaryFrontendLogPath,
        logStream: secondaryFrontendLogStream,
        spawnOnPort: (port) => spawnVite(port, resolvedSecondaryBackendURL, 'secondary'),
        onSpawn: (pgid) => {
          secondaryFrontendPgid = pgid
        },
      })
      secondaryFrontendPgid = secondaryFrontend.pgid
      secondaryBaseURL = secondaryFrontend.url
      await warmFrontend('第二前端 Vite 同源代理服务', secondaryBaseURL)
    }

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
        runProbe: runHelperCommand,
      })
      writeHarnessLog(`真实 Procrastinate worker 已就绪：workerPgid=${String(workerPgid)}`)
    }

    let mockAiProviderURL: string | null = null
    if (startMockAiProvider && mockAiProviderLogPath !== null && mockAiCapturePath !== null) {
      writeHarnessLog(`启动本地回环模拟 AI 供应商（capture=${mockAiCapturePath}）`)
      mockAiProviderLogStream = createWriteStream(mockAiProviderLogPath, { flags: 'a' })
      const mockAiProvider = await startHttpService({
        label: '本地回环模拟 AI 供应商',
        host: '127.0.0.1',
        healthPath: '/__mock/status',
        logPath: mockAiProviderLogPath,
        logStream: mockAiProviderLogStream,
        spawnOnPort: (port) =>
          spawn(
            'uv',
            [
              'run',
              '--directory',
              BACKEND_DIR,
              'python',
              '-m',
              'scripts.mock_ai_provider',
              '--host',
              '127.0.0.1',
              '--port',
              String(port),
              '--capture',
              mockAiCapturePath,
            ],
            {
              cwd: REPO_ROOT,
              env: backendEnv,
              detached: true,
              stdio: ['ignore', 'pipe', 'pipe'],
            },
          ),
        onSpawn: (pgid) => {
          mockAiProviderPgid = pgid
        },
      })
      mockAiProviderPgid = mockAiProvider.pgid
      mockAiProviderURL = mockAiProvider.url
      writeHarnessLog(`本地模拟 AI 供应商已就绪：${mockAiProviderURL} mockAiProviderPgid=${String(mockAiProviderPgid)}`)
    }

    writeHarnessLog(`启动前端 Vite 同源代理服务 -> ${backendURL}`)
    frontendLogStream = createWriteStream(frontendLogPath, { flags: 'a' })
    const frontend = await startHttpService({
      label: '前端 Vite 同源代理服务',
      host: 'localhost',
      healthPath: '/api/v1/health',
      logPath: frontendLogPath,
      logStream: frontendLogStream,
      spawnOnPort: (port) => spawnVite(port, backendURL, 'primary'),
      onSpawn: (pgid) => {
        frontendPgid = pgid
      },
    })
    frontendPgid = frontend.pgid
    const baseURL = frontend.url
    await warmFrontend('前端 Vite 同源代理服务', baseURL)

    if (
      (startWorker && workerPgid === null) ||
      (startMockAiProvider && mockAiProviderPgid === null) ||
      (startSecondaryBackend && (secondaryBackendPgid === null || secondaryFrontendPgid === null))
    ) {
      throw new Error('未能获取后端、worker 或前端子进程组 PGID')
    }
    const resolvedBackendPgid = backendPgid
    const resolvedSecondaryBackendPgid = secondaryBackendPgid
    const resolvedFrontendPgid = frontendPgid
    const resolvedSecondaryFrontendPgid = secondaryFrontendPgid
    const resolvedWorkerPgid = workerPgid
    const resolvedMockAiProviderPgid = mockAiProviderPgid
    writeHarnessLog(
      `全栈 E2E 环境就绪：baseURL=${baseURL} backendPgid=${String(resolvedBackendPgid)} ` +
        `secondaryBaseURL=${String(secondaryBaseURL)} secondaryBackendPgid=${String(resolvedSecondaryBackendPgid)} ` +
        `workerPgid=${String(resolvedWorkerPgid)} mockAiProviderPgid=${String(resolvedMockAiProviderPgid)} ` +
        `frontendPgid=${String(resolvedFrontendPgid)}`,
    )

    return {
      baseURL,
      backendURL,
      secondaryBaseURL,
      secondaryBackendURL,
      mockAiProviderURL,
      mockAiCapturePath,
      databaseName,
      runId,
      backendPid: resolvedBackendPgid,
      secondaryBackendPid: resolvedSecondaryBackendPgid,
      frontendPid: resolvedFrontendPgid,
      secondaryFrontendPid: resolvedSecondaryFrontendPgid,
      workerPid: resolvedWorkerPgid,
      mockAiProviderPid: resolvedMockAiProviderPgid,
      backendLogPath,
      secondaryBackendLogPath,
      frontendLogPath,
      secondaryFrontendLogPath,
      workerLogPath,
      mockAiProviderLogPath,
      harnessLogPath,
      async createPlatformAdmin(input) {
        const result = await runHelperCommand(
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
        const result = await runHelperCommand(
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
      async approveHighRiskByCli(input) {
        return runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'app.cli',
            'platform',
            'approve-high-risk',
            input.approvalId,
            '--operator',
            input.operator,
            '--reason',
            input.reason,
          ],
          { cwd: REPO_ROOT, env: backendEnv },
        )
      },
      async createConflictTenantDatabase(tenantCode) {
        const result = await runHelperCommand(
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
        const result = await runHelperCommand(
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
        const result = await runHelperCommand(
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
        const result = await runHelperCommand(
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
      async inspectPlatformSecret(input) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'inspect-platform-secret',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--key',
            input.key,
            '--forbidden-plaintext',
            input.forbiddenPlaintext,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`直连核验平台敏感配置密文失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'inspect-platform-secret')
        return {
          exists: Boolean(parsed.exists),
          hasValueJson: Boolean(parsed.has_value_json),
          hasCiphertext: Boolean(parsed.has_ciphertext),
          ciphertextLen: Number(parsed.ciphertext_len ?? 0),
          last4: typeof parsed.last4 === 'string' ? parsed.last4 : null,
          plaintextInConfigRow: Boolean(parsed.plaintext_in_config_row),
          auditEventCount: Number(parsed.audit_event_count ?? 0),
          plaintextInAudit: Boolean(parsed.plaintext_in_audit),
        }
      },
      async installStep5FailureTrigger(tenantCode) {
        const result = await runHelperCommand(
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
        const result = await runHelperCommand(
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
      async seedOrgAuthGoldenSample(input) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'seed-org-auth-golden',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--alpha-code',
            input.alphaCode,
            '--beta-code',
            input.betaCode,
          ],
          { cwd: REPO_ROOT, env: backendEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`初始化跨部门权限黄金样表失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'seed-org-auth-golden')
        return {
          adminUsername: String(parsed.admin_username),
          alphaTenantId: String(parsed.alpha_tenant_id),
          alphaCode: String(parsed.alpha_code),
          alphaName: String(parsed.alpha_name),
          betaTenantId: String(parsed.beta_tenant_id),
          betaCode: String(parsed.beta_code),
          betaName: String(parsed.beta_name),
          zmEmployeeId: String(parsed.zm_employee_id),
          zmSales1AssignmentId: String(parsed.zm_sales1_assignment_id),
          initialPasswords: parsed.initial_passwords as Record<string, string>,
        }
      },
      async seedOrgAuthBulkEmployees(input) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'seed-org-auth-bulk-employees',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--tenant-code',
            input.tenantCode,
            '--department-name',
            input.departmentName ?? '销售一部',
            '--count',
            String(input.count ?? 2005),
          ],
          { cwd: REPO_ROOT, env: backendEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`批量补足异步导出员工失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'seed-org-auth-bulk-employees')
        return Number(parsed.created)
      },
      async seedAuditorSample(tenantCode) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'seed-auditor-sample',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--tenant-code',
            tenantCode,
          ],
          { cwd: REPO_ROOT, env: backendEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`初始化租户审计员失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'seed-auditor-sample')
        return {
          username: String(parsed.username),
          displayName: String(parsed.display_name),
          employeeNo: String(parsed.employee_no),
          employeeId: String(parsed.employee_id),
          initialPassword: String(parsed.initial_password),
        }
      },
      async inspectPlatformSessions(username) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'inspect-platform-sessions',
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
          throw new Error(`核验平台会话状态失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'inspect-platform-sessions')
        return {
          total: Number(parsed.total),
          activeCount: Number(parsed.active_count),
          revokedCount: Number(parsed.revoked_count),
          latestStatus: typeof parsed.latest_status === 'string' ? parsed.latest_status : null,
        }
      },
      async installExportTechFailTrigger(tenantCode) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'install-export-tech-fail-trigger',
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
          throw new Error(`安装导出技术故障触发器失败（exit=${String(result.exitCode)}）：${detail}`)
        }
      },
      async removeExportTechFailTrigger(tenantCode) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'remove-export-tech-fail-trigger',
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
          throw new Error(`移除导出技术故障触发器失败（exit=${String(result.exitCode)}）：${detail}`)
        }
      },
      async installExportPermRevokeTrigger(tenantCode) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'install-export-perm-revoke-trigger',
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
          throw new Error(`安装导出权限撤销触发器失败（exit=${String(result.exitCode)}）：${detail}`)
        }
      },
      async removeExportPermRevokeTrigger(tenantCode) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'remove-export-perm-revoke-trigger',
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
          throw new Error(`移除导出权限撤销触发器失败（exit=${String(result.exitCode)}）：${detail}`)
        }
      },
      async prepareRetentionFixture(tenantCode) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'prepare-retention-fixture',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--tenant-code',
            tenantCode,
            '--storage-root',
            storageDir,
          ],
          { cwd: REPO_ROOT, env: backendEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`预置留存清理夹具失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'prepare-retention-fixture')
        return {
          platformOldPartition: String(parsed.platform_old_partition),
          platformKeepPartition: String(parsed.platform_keep_partition),
          tenantOpsOldPartition: String(parsed.tenant_ops_old_partition),
          tenantOpsKeepPartition: String(parsed.tenant_ops_keep_partition),
          tenantAccessOldPartition: String(parsed.tenant_access_old_partition),
          tenantAccessKeepPartition: String(parsed.tenant_access_keep_partition),
          expiredExportFileId: String(parsed.expired_export_file_id),
          expiredExportDiskPath: String(parsed.expired_export_disk_path),
          staleStagedFileId: String(parsed.stale_staged_file_id),
          staleStagedDiskPath: String(parsed.stale_staged_disk_path),
          usedBytesBefore: Number(parsed.used_bytes_before),
        }
      },
      async inspectRetentionState(input) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'inspect-retention-state',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--tenant-code',
            input.tenantCode,
            '--platform-partitions',
            ...input.platformPartitions,
            '--tenant-partitions',
            ...input.tenantPartitions,
            '--file-ids',
            ...input.fileIds,
            '--disk-paths',
            ...input.diskPaths,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`核验留存清理状态失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'inspect-retention-state')
        return {
          platformPartitions: parsed.platform_partitions as Record<string, boolean>,
          tenantPartitions: parsed.tenant_partitions as Record<string, boolean>,
          fileStatuses: parsed.file_statuses as Record<string, string | null>,
          diskExists: parsed.disk_exists as Record<string, boolean>,
          usedBytes: Number(parsed.used_bytes),
        }
      },
      async runRetentionCli(input) {
        const scopeArgs = input.platform ? ['--platform'] : ['--tenant', input.tenantCode ?? '']
        return runHelperCommand(
          'uv',
          ['run', '--directory', BACKEND_DIR, 'python', '-m', 'app.cli', 'retention', 'run', ...scopeArgs],
          { cwd: REPO_ROOT, env: backendEnv },
        )
      },
      async inspectXlsxWatermark(filePath) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'inspect-xlsx-watermark',
            '--file-path',
            filePath,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`解析导出工作簿水印失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'inspect-xlsx-watermark')
        return {
          sheetTitle: String(parsed.sheet_title),
          headerText: String(parsed.header_text),
          footerText: String(parsed.footer_text),
          firstRowValues: Array.isArray(parsed.first_row_values) ? parsed.first_row_values.map(String) : [],
          rowCount: Number(parsed.row_count),
        }
      },
      async inspectAiConversationState(input) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'inspect-ai-conv-state',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--tenant-code',
            input.tenantCode,
            '--conversation-id',
            input.conversationId,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`核验 AI 会话删除状态失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'inspect-ai-conv-state')
        return {
          conversationExists: Boolean(parsed.conversation_exists),
          deletedAt: typeof parsed.deleted_at === 'string' ? parsed.deleted_at : null,
          messageCount: Number(parsed.message_count),
          modelCallCount: Number(parsed.model_call_count),
          confirmationCount: Number(parsed.confirmation_count),
        }
      },
      async inspectAiAuditEvent(input) {
        const result = await runHelperCommand(
          'uv',
          [
            'run',
            '--directory',
            BACKEND_DIR,
            'python',
            '-m',
            'scripts.e2e_db',
            'inspect-ai-audit',
            '--database',
            databaseName,
            '--run-id',
            runId,
            '--tenant-code',
            input.tenantCode,
            '--target-id',
            input.targetId,
          ],
          { cwd: REPO_ROOT, env: dbEnv },
        )
        if (result.exitCode !== 0) {
          const detail = redactSensitiveText(result.stderr.trim() || result.stdout.trim())
          throw new Error(`核验 AI 写入审计失败（exit=${String(result.exitCode)}）：${detail}`)
        }
        const parsed = parseLastJsonLine(result.stdout, 'inspect-ai-audit')
        return {
          found: Boolean(parsed.found),
          action: typeof parsed.action === 'string' ? parsed.action : null,
          viaAi: Boolean(parsed.via_ai),
          confirmationId: typeof parsed.confirmation_id === 'string' ? parsed.confirmation_id : null,
        }
      },
      async runTrackedHelperScript(nodeScript) {
        return runHelperCommand(process.execPath, ['-e', nodeScript], { cwd: FRONTEND_DIR, env: dbEnv })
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
