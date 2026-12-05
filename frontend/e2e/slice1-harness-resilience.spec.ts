import { spawn, spawnSync } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { expect, test } from '@playwright/test'

const E2E_DIR = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(E2E_DIR, '..')
const REPO_ROOT = resolve(FRONTEND_DIR, '..')
const BACKEND_DIR = resolve(REPO_ROOT, 'backend')
const PROBE_SCRIPT = resolve(E2E_DIR, 'support', 'harness-sigterm-probe.ts')
const RUNNER_SCRIPT = resolve(E2E_DIR, 'support', 'run-with-diagnostics.ts')

interface ProbeEvent {
  event: 'READY' | 'BEFORE_DROP'
  databaseName: string
  runId: string
  backendPid: number
  frontendPid: number
}

function isProcessAlive(pid: number): boolean {
  try {
    process.kill(pid, 0)
    return true
  } catch (error) {
    return (error as NodeJS.ErrnoException).code !== 'ESRCH'
  }
}

function runE2EDbAssertClean(runId: string): { status: number; output: string } {
  const result = spawnSync(
    'uv',
    [
      'run',
      '--directory',
      BACKEND_DIR,
      'python',
      '-m',
      'scripts.e2e_db',
      'assert-clean',
      '--prefix',
      'zghmvp_e2e_',
      '--run-id',
      runId,
    ],
    {
      cwd: REPO_ROOT,
      env: process.env,
      encoding: 'utf8',
    },
  )
  return {
    status: result.status ?? 1,
    output: `${result.stdout}${result.stderr}`.trim(),
  }
}

function runE2EDbFallbackCleanup(runId: string): void {
  spawnSync(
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
    {
      cwd: REPO_ROOT,
      env: process.env,
      stdio: 'ignore',
    },
  )
}

function waitForProbeEvent(
  mode: 'running' | 'teardown',
  runId: string,
  expectedEvent: 'READY' | 'BEFORE_DROP',
): Promise<{
  child: ReturnType<typeof spawn>
  event: ProbeEvent
  exitPromise: Promise<{ code: number | null; signal: NodeJS.Signals | null }>
}> {
  return new Promise((resolveReady, rejectReady) => {
    const child = spawn(process.execPath, [PROBE_SCRIPT, mode, runId], {
      cwd: FRONTEND_DIR,
      env: process.env,
      stdio: ['ignore', 'pipe', 'pipe'],
    })

    let stdoutBuffer = ''
    let stderrBuffer = ''
    let settled = false

    const exitPromise = new Promise<{ code: number | null; signal: NodeJS.Signals | null }>((resolveExit) => {
      child.once('exit', (code, signal) => {
        if (!settled) {
          settled = true
          rejectReady(
            new Error(
              `probe 子进程在输出 ${expectedEvent} 前退出（code=${String(code)}, signal=${String(signal)}）：${stderrBuffer}`,
            ),
          )
        }
        resolveExit({ code, signal })
      })
    })

    child.stderr.on('data', (chunk: Buffer) => {
      stderrBuffer += chunk.toString('utf8')
    })

    child.stdout.on('data', (chunk: Buffer) => {
      stdoutBuffer += chunk.toString('utf8')
      for (const rawLine of stdoutBuffer.split(/\r?\n/)) {
        const line = rawLine.trim()
        if (!line.startsWith('{')) {
          continue
        }
        try {
          const parsed: unknown = JSON.parse(line)
          if (
            typeof parsed === 'object' &&
            parsed !== null &&
            'event' in parsed &&
            parsed.event === expectedEvent &&
            'databaseName' in parsed &&
            'runId' in parsed &&
            'backendPid' in parsed &&
            'frontendPid' in parsed &&
            typeof parsed.databaseName === 'string' &&
            typeof parsed.runId === 'string' &&
            typeof parsed.backendPid === 'number' &&
            typeof parsed.frontendPid === 'number'
          ) {
            settled = true
            resolveReady({
              child,
              event: {
                event: expectedEvent,
                databaseName: parsed.databaseName,
                runId: parsed.runId,
                backendPid: parsed.backendPid,
                frontendPid: parsed.frontendPid,
              },
              exitPromise,
            })
            return
          }
        } catch {
          // 忽略非 JSON 行
        }
      }
    })
  })
}

test.describe.serial('B2 回归：fullstack-harness 收到 SIGTERM 时可靠终止子进程组并清除临时库', () => {
  test('teardown 已开始但尚未删库时收到 SIGTERM：限时内退出并清除临时库与 uvicorn/Vite 进程组', async () => {
    const runId = `sigterm-td-${randomBytes(4).toString('hex')}`
    const { child, event, exitPromise } = await waitForProbeEvent('teardown', runId, 'BEFORE_DROP')
    try {
      // 此时 teardown 已开始、尚未执行删库，本轮临时库仍存在
      expect(runE2EDbAssertClean(runId).status).toBe(1)

      child.kill('SIGTERM')
      const exitResult = await Promise.race([
        exitPromise,
        new Promise<never>((_resolve, reject) => {
          setTimeout(() => {
            reject(new Error('probe 子进程在收到 SIGTERM 后超过 10s 未退出'))
          }, 10_000)
        }),
      ])

      expect(exitResult.signal === 'SIGTERM' || (exitResult.code !== null && exitResult.code !== 0)).toBe(true)
      await expect.poll(() => isProcessAlive(event.backendPid), { timeout: 5_000 }).toBe(false)
      await expect.poll(() => isProcessAlive(event.frontendPid), { timeout: 5_000 }).toBe(false)

      const cleanCheck = runE2EDbAssertClean(runId)
      expect(cleanCheck.status, cleanCheck.output).toBe(0)
    } finally {
      if (child.exitCode === null && child.signalCode === null) {
        child.kill('SIGKILL')
      }
      runE2EDbFallbackCleanup(runId)
    }
  })

  test('服务运行期间收到 SIGTERM：限时内退出并清除临时库与活跃中的 uvicorn/Vite 进程组', async () => {
    const runId = `sigterm-run-${randomBytes(4).toString('hex')}`
    const { child, event, exitPromise } = await waitForProbeEvent('running', runId, 'READY')
    try {
      expect(isProcessAlive(event.backendPid)).toBe(true)
      expect(isProcessAlive(event.frontendPid)).toBe(true)
      expect(runE2EDbAssertClean(runId).status).toBe(1)

      child.kill('SIGTERM')
      const exitResult = await Promise.race([
        exitPromise,
        new Promise<never>((_resolve, reject) => {
          setTimeout(() => {
            reject(new Error('probe 子进程在收到 SIGTERM 后超过 10s 未退出'))
          }, 10_000)
        }),
      ])

      expect(exitResult.signal === 'SIGTERM' || (exitResult.code !== null && exitResult.code !== 0)).toBe(true)
      await expect.poll(() => isProcessAlive(event.backendPid), { timeout: 5_000 }).toBe(false)
      await expect.poll(() => isProcessAlive(event.frontendPid), { timeout: 5_000 }).toBe(false)

      const cleanCheck = runE2EDbAssertClean(runId)
      expect(cleanCheck.status, cleanCheck.output).toBe(0)
    } finally {
      if (child.exitCode === null && child.signalCode === null) {
        child.kill('SIGKILL')
      }
      runE2EDbFallbackCleanup(runId)
    }
  })
})

test.describe('B3 回归：启动期失败与提前退出时保留非 0 退出码与脱敏诊断日志', () => {
  test('模拟全局 Vite 启动失败与敏感凭据输出：保留原非 0 退出码、写入诊断日志并脱敏连接串/口令', () => {
    const sandboxDir = mkdtempSync(resolve(tmpdir(), 'zghmvp-b3-vite-fail-'))
    const testResultsDir = resolve(sandboxDir, 'test-results')
    const reportDir = resolve(sandboxDir, 'playwright-report')

    try {
      const result = spawnSync(
        process.execPath,
        [
          RUNNER_SCRIPT,
          '--',
          process.execPath,
          '-e',
          [
            "console.error('Error: Vite startup failed on port 5173')",
            "console.error('postgresql+psycopg://postgres:SuperSecretPgPass@localhost:5432/postgres')",
            "console.error('TOKEN_SIGNING_KEY=0123456789abcdef0123456789abcdef')",
            "console.error('初始密码（仅显示一次，首次登录必须修改）：OneTimeSecret#99')",
            'process.exit(17)',
          ].join('; '),
        ],
        {
          cwd: FRONTEND_DIR,
          env: {
            ...process.env,
            E2E_TEST_RESULTS_DIR: testResultsDir,
            E2E_REPORT_DIR: reportDir,
          },
          encoding: 'utf8',
        },
      )

      expect(result.status).toBe(17)

      const runnerLogPath = resolve(testResultsDir, 'e2e-logs', 'playwright-runner.log')
      expect(existsSync(runnerLogPath)).toBe(true)
      expect(existsSync(reportDir)).toBe(true)

      const logContent = readFileSync(runnerLogPath, 'utf8')
      expect(logContent).toContain('Vite startup failed on port 5173')
      expect(logContent).toContain('postgresql+psycopg://postgres:***@localhost:5432/postgres')
      expect(logContent).toContain('TOKEN_SIGNING_KEY=***')
      expect(logContent).not.toContain('SuperSecretPgPass')
      expect(logContent).not.toContain('0123456789abcdef0123456789abcdef')
      expect(logContent).not.toContain('OneTimeSecret#99')
    } finally {
      rmSync(sandboxDir, { recursive: true, force: true })
    }
  })

  test('模拟 Playwright 提前退出（无效参数导致未生成报告）：仍保留非 0 退出码并产出诊断日志', () => {
    const sandboxDir = mkdtempSync(resolve(tmpdir(), 'zghmvp-b3-pw-exit-'))
    const testResultsDir = resolve(sandboxDir, 'test-results')
    const reportDir = resolve(sandboxDir, 'playwright-report')

    try {
      const result = spawnSync(
        process.execPath,
        [RUNNER_SCRIPT, '--', 'pnpm', 'exec', 'playwright', 'test', '--non-existent-flag-for-b3-check'],
        {
          cwd: FRONTEND_DIR,
          env: {
            ...process.env,
            E2E_TEST_RESULTS_DIR: testResultsDir,
            E2E_REPORT_DIR: reportDir,
          },
          encoding: 'utf8',
        },
      )

      expect(result.status).not.toBe(0)

      const runnerLogPath = resolve(testResultsDir, 'e2e-logs', 'playwright-runner.log')
      expect(existsSync(runnerLogPath)).toBe(true)
      const logContent = readFileSync(runnerLogPath, 'utf8')
      expect(logContent).toContain('unknown option')
    } finally {
      rmSync(sandboxDir, { recursive: true, force: true })
    }
  })
})
