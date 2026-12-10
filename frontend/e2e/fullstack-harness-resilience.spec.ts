import { spawn, spawnSync } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { expect, test } from '@playwright/test'

import {
  isProcessGroupAlive,
  resolveWorkerScopedRunId,
  startFullstackEnv,
  stopProcessGroup,
  stopProcessGroupSync,
} from './support/fullstack-harness'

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

// 本用例按基准运行标识执行 cleanup / assert-clean，并行时必须限定在本 worker 的子运行标识内（见 resolveWorkerScopedRunId）
function resolveBaseRunId(): string {
  const fromEnv = process.env.E2E_RUN_ID?.trim()
  if (fromEnv && /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,39}$/.test(fromEnv)) {
    return resolveWorkerScopedRunId(fromEnv)
  }
  return resolveWorkerScopedRunId(`local-${randomBytes(4).toString('hex')}`)
}

function listMemberPidsInProcessGroup(targetPgid: number): number[] {
  const result = spawnSync('ps', ['-ax', '-o', 'pid=,pgid='], { encoding: 'utf8' })
  if (result.status !== 0) {
    return []
  }
  const pids: number[] = []
  for (const rawLine of result.stdout.split(/\r?\n/)) {
    const parts = rawLine.trim().split(/\s+/)
    if (parts.length < 2) {
      continue
    }
    const pid = Number.parseInt(parts[0] ?? '', 10)
    const pgid = Number.parseInt(parts[1] ?? '', 10)
    if (Number.isInteger(pid) && pid > 0 && pgid === targetPgid) {
      pids.push(pid)
    }
  }
  return pids
}

function buildProbeRunId(baseRunId: string, tag: string): string {
  const suffix = `-probe-${tag}-${randomBytes(3).toString('hex')}`
  const maxBaseLength = Math.max(1, 64 - suffix.length)
  return `${baseRunId.slice(0, maxBaseLength)}${suffix}`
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

function runE2EDbCleanup(runId: string): { status: number; output: string } {
  const result = spawnSync(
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
      encoding: 'utf8',
    },
  )
  return {
    status: result.status ?? 1,
    output: `${result.stdout}${result.stderr}`.trim(),
  }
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
    // 探针是独立进程，不能共用所在 worker 的端口区段（各自的游标会从同一起点分配），改用系统临时端口
    const probeEnv: NodeJS.ProcessEnv = { ...process.env }
    delete probeEnv.E2E_PORT_BASE
    delete probeEnv.TEST_PARALLEL_INDEX
    const child = spawn(process.execPath, [PROBE_SCRIPT, mode, runId], {
      cwd: FRONTEND_DIR,
      env: probeEnv,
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

test.describe.serial('B2 回归：fullstack-harness 进程组清理、SIGTERM 韧性与 probe 命名空间兜底清理', () => {
  // 该组用例启动真实 uvicorn + Vite + PG 18 并验证有界超时告警；2-vCPU CI 环境下需放宽单测超时（内部 5s/10s 有界断言不变）
  test.describe.configure({ timeout: 90_000 })

  test('teardown 已开始但尚未删库时收到 SIGTERM：限时内退出并清除临时库与 uvicorn/Vite 进程组', async () => {
    const baseRunId = resolveBaseRunId()
    const runId = buildProbeRunId(baseRunId, 'td')
    const { child, event, exitPromise } = await waitForProbeEvent('teardown', runId, 'BEFORE_DROP')
    try {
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
      await expect.poll(() => isProcessGroupAlive(event.backendPid), { timeout: 5_000 }).toBe(false)
      await expect.poll(() => isProcessGroupAlive(event.frontendPid), { timeout: 5_000 }).toBe(false)

      const cleanCheck = runE2EDbAssertClean(runId)
      expect(cleanCheck.status, cleanCheck.output).toBe(0)
    } finally {
      if (child.exitCode === null && child.signalCode === null) {
        child.kill('SIGKILL')
      }
      runE2EDbCleanup(baseRunId)
    }
  })

  test('服务运行期间收到 SIGTERM：限时内退出并清除临时库与活跃中的 uvicorn/Vite 进程组', async () => {
    const baseRunId = resolveBaseRunId()
    const runId = buildProbeRunId(baseRunId, 'run')
    const { child, event, exitPromise } = await waitForProbeEvent('running', runId, 'READY')
    try {
      expect(isProcessGroupAlive(event.backendPid)).toBe(true)
      expect(isProcessGroupAlive(event.frontendPid)).toBe(true)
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
      await expect.poll(() => isProcessGroupAlive(event.backendPid), { timeout: 5_000 }).toBe(false)
      await expect.poll(() => isProcessGroupAlive(event.frontendPid), { timeout: 5_000 }).toBe(false)

      const cleanCheck = runE2EDbAssertClean(runId)
      expect(cleanCheck.status, cleanCheck.output).toBe(0)
    } finally {
      if (child.exitCode === null && child.signalCode === null) {
        child.kill('SIGKILL')
      }
      runE2EDbCleanup(baseRunId)
    }
  })

  test('B2-b 回归：进程组长先退出但同组子进程存活时，仍按 -pgid 识别并彻底清理子孙进程', async () => {
    const leader = spawn(
      process.execPath,
      [
        '-e',
        [
          "const { spawn } = require('node:child_process');",
          "const grandchild = spawn(process.execPath, ['-e', 'setInterval(() => {}, 10_000)'], { stdio: 'ignore' });",
          'process.stdout.write(String(grandchild.pid) + "\\n");',
          'process.exit(0);',
        ].join(' '),
      ],
      {
        detached: true,
        stdio: ['ignore', 'pipe', 'ignore'],
      },
    )

    const pgid = leader.pid
    expect(pgid).toBeDefined()
    if (pgid === undefined) {
      throw new Error('未能获取测试进程组 PGID')
    }

    try {
      const grandchildPidRaw = await new Promise<string>((resolveOut) => {
        let buf = ''
        leader.stdout.on('data', (chunk: Buffer) => {
          buf += chunk.toString('utf8')
        })
        leader.once('close', () => {
          resolveOut(buf.trim())
        })
      })
      const grandchildPid = Number.parseInt(grandchildPidRaw, 10)
      expect(Number.isInteger(grandchildPid)).toBe(true)
      expect(grandchildPid).toBeGreaterThan(0)

      // 组长已退出，但同组子进程仍在运行，按 -pgid 判定必须为存活
      expect(leader.exitCode).toBe(0)
      expect(isProcessGroupAlive(pgid)).toBe(true)

      await stopProcessGroup(pgid, 1_500)
      expect(isProcessGroupAlive(pgid)).toBe(false)
      expect(() => {
        process.kill(grandchildPid, 0)
      }).toThrow()
    } finally {
      await stopProcessGroup(pgid, 500)
    }
  })

  test('B2-b 回归：probe 遭遇 SIGKILL 异常退出后，外层按 E2E_RUN_ID 执行 cleanup 可彻底清除遗留探针库', async () => {
    const baseRunId = resolveBaseRunId()
    const probeRunId = buildProbeRunId(baseRunId, 'kill')
    const { child, event, exitPromise } = await waitForProbeEvent('running', probeRunId, 'READY')
    try {
      expect(runE2EDbAssertClean(baseRunId).status).toBe(1)

      // 模拟极端 SIGKILL 导致 probe 无法执行自身清理，由外层进程组清理与 CI 级 cleanup 兜底
      child.kill('SIGKILL')
      await exitPromise
      await stopProcessGroup(event.frontendPid, 1_500)
      await stopProcessGroup(event.backendPid, 1_500)

      expect(runE2EDbAssertClean(baseRunId).status).toBe(1)
      const cleanupResult = runE2EDbCleanup(baseRunId)
      expect(cleanupResult.status, cleanupResult.output).toBe(0)
      expect(runE2EDbAssertClean(baseRunId).status).toBe(0)
    } finally {
      await stopProcessGroup(event.frontendPid, 500)
      await stopProcessGroup(event.backendPid, 500)
      runE2EDbCleanup(baseRunId)
    }
  })

  test('B4 回归：真实 uvicorn/Vite 进程组内子进程及忽略 SIGTERM 的同组子进程均按 -pgid 彻底清除', async () => {
    // 1. 组长立即退出且同组子进程忽略 SIGTERM 时，stopProcessGroup 升级 SIGKILL(-pgid) 并确认返回 ESRCH
    const leader = spawn(
      process.execPath,
      [
        '-e',
        [
          "const { spawn } = require('node:child_process');",
          'const stubborn = spawn(',
          '  process.execPath,',
          "  ['-e', \"process.on('SIGTERM', () => {}); setInterval(() => {}, 10_000);\"],",
          "  { stdio: 'ignore' },",
          ');',
          'process.stdout.write(String(stubborn.pid) + "\\n");',
          'process.exit(0);',
        ].join(' '),
      ],
      {
        detached: true,
        stdio: ['ignore', 'pipe', 'ignore'],
      },
    )
    const stubbornPgid = leader.pid
    expect(stubbornPgid).toBeDefined()
    if (stubbornPgid === undefined) {
      throw new Error('未能获取顽固子进程测试组 PGID')
    }
    try {
      const stubbornPidRaw = await new Promise<string>((resolveOut) => {
        let buf = ''
        leader.stdout.on('data', (chunk: Buffer) => {
          buf += chunk.toString('utf8')
        })
        leader.once('close', () => {
          resolveOut(buf.trim())
        })
      })
      const stubbornPid = Number.parseInt(stubbornPidRaw, 10)
      expect(stubbornPid).toBeGreaterThan(0)
      expect(isProcessGroupAlive(stubbornPgid)).toBe(true)

      await stopProcessGroup(stubbornPgid, 150)
      expect(isProcessGroupAlive(stubbornPgid)).toBe(false)
      expect(() => {
        process.kill(stubbornPid, 0)
      }).toThrow()
    } finally {
      await stopProcessGroup(stubbornPgid, 100)
    }

    // 2. 启动真实全栈 uvicorn + Vite 环境，记录两组全部成员 PID（含 Vite 子进程）及在途冲突库辅助子进程，验证 stop() 零残留
    const baseRunId = resolveBaseRunId()
    const runId = buildProbeRunId(baseRunId, 'b4grp')
    const env = await startFullstackEnv({
      dbPrefix: 'zghmvp_e2e_probe',
      runId,
    })
    const backendMemberPids = listMemberPidsInProcessGroup(env.backendPid)
    const frontendMemberPids = listMemberPidsInProcessGroup(env.frontendPid)
    try {
      expect(backendMemberPids.length).toBeGreaterThan(0)
      expect(frontendMemberPids.length).toBeGreaterThan(0)

      // 并发发起在途冲突库辅助命令并立即调用 stop()：stop() 必须先终止/等待辅助子进程再删库，零残库零残进程
      const inflightConflict = env
        .createConflictTenantDatabase(`e2e_h_${randomBytes(3).toString('hex')}`)
        .catch(() => undefined)
      await env.stop()
      await inflightConflict

      expect(isProcessGroupAlive(env.backendPid)).toBe(false)
      expect(isProcessGroupAlive(env.frontendPid)).toBe(false)
      for (const pid of [...backendMemberPids, ...frontendMemberPids]) {
        expect(() => {
          process.kill(pid, 0)
        }).toThrow()
      }
      const cleanCheck = runE2EDbAssertClean(runId)
      expect(cleanCheck.status, cleanCheck.output).toBe(0)
    } finally {
      await stopProcessGroup(env.frontendPid, 500)
      await stopProcessGroup(env.backendPid, 500)
      runE2EDbCleanup(baseRunId)
    }
  })

  test('B4 回归：模拟进程组在 SIGKILL 后仍未返回 ESRCH 时，stop() 与 stopProcessGroup 必须抛错告警', async () => {
    // 1. 直接核验 stopProcessGroup 与 stopProcessGroupSync 在存活残留时抛出明确错误
    await expect(
      stopProcessGroup(999_991, 50, {
        isAlive: () => true,
        sendSignal: () => {},
        sigkillWaitTimeoutMs: 60,
      }),
    ).rejects.toThrow(/未返回 ESRCH/)

    expect(() => {
      stopProcessGroupSync(999_992, 50, {
        isAlive: () => true,
        sendSignal: () => {},
        sigkillWaitTimeoutMs: 60,
      })
    }).toThrow(/未返回 ESRCH/)

    // 2. 在真实 startFullstackEnv teardown 中模拟 Vite 进程组经 SIGKILL 仍存活：env.stop() 必须抛出 AggregateError
    const baseRunId = resolveBaseRunId()
    const runId = buildProbeRunId(baseRunId, 'b4surv')
    let targetUnkillablePgid: number | null = null

    const env = await startFullstackEnv({
      dbPrefix: 'zghmvp_e2e_probe',
      runId,
      processOps: {
        isAlive: (pgid) => isProcessGroupAlive(pgid),
        sendSignal: (pgid, sig) => {
          if (targetUnkillablePgid !== null && pgid === targetUnkillablePgid) {
            return
          }
          try {
            process.kill(-pgid, sig)
          } catch {
            // 忽略已退出进程组
          }
        },
        sigkillWaitTimeoutMs: 100,
      },
    })
    targetUnkillablePgid = env.frontendPid

    try {
      await expect(env.stop()).rejects.toThrow(/停止 E2E 环境时发生错误[\s\S]*未返回 ESRCH/)
      expect(isProcessGroupAlive(env.frontendPid)).toBe(true)
      expect(isProcessGroupAlive(env.backendPid)).toBe(false)
      // 即使单个进程组终止报错，临时数据库仍必须已完成删库清理
      const cleanCheck = runE2EDbAssertClean(runId)
      expect(cleanCheck.status, cleanCheck.output).toBe(0)
    } finally {
      targetUnkillablePgid = null
      await stopProcessGroup(env.frontendPid, 1_500)
      await stopProcessGroup(env.backendPid, 500)
      expect(isProcessGroupAlive(env.frontendPid)).toBe(false)
      runE2EDbCleanup(baseRunId)
    }
  })

  test('R2-B4 回归：孙进程持开 stdout 且忽略 SIGTERM 时，正常同步/异步清理彻底杀净，模拟不可杀残留时 5s 内有界报错绝不挂死', async () => {
    const sandboxDir = mkdtempSync(resolve(tmpdir(), 'zghmvp-r2b4-helper-'))
    try {
      // 1. 同步清理路径：组长立即退出（含未回收僵尸态）、孙进程继承并持开 stdout/stderr 且忽略 SIGTERM 时，stopProcessGroupSync 杀净孙进程
      const syncPidFile = resolve(sandboxDir, 'sync-pids.txt')
      const syncLeader = spawn(
        process.execPath,
        [
          '-e',
          [
            "const { spawn } = require('node:child_process');",
            "const { writeFileSync } = require('node:fs');",
            'const gc = spawn(',
            '  process.execPath,',
            "  ['-e', \"process.on('SIGTERM', () => {}); setInterval(() => {}, 10_000);\"],",
            "  { stdio: ['ignore', 'inherit', 'inherit'] },",
            ');',
            `writeFileSync(${JSON.stringify(syncPidFile)}, String(process.pid) + ':' + String(gc.pid));`,
            'process.exit(0);',
          ].join(' '),
        ],
        {
          detached: true,
          stdio: ['ignore', 'pipe', 'pipe'],
        },
      )
      const syncPgid = syncLeader.pid
      expect(syncPgid).toBeDefined()
      if (syncPgid === undefined) {
        throw new Error('未能获取同步清理测试组 PGID')
      }
      try {
        await expect
          .poll(() => (existsSync(syncPidFile) ? readFileSync(syncPidFile, 'utf8').trim() : ''), { timeout: 3_000 })
          .toMatch(/^\d+:\d+$/)
        const syncGrandchildPid = Number.parseInt(readFileSync(syncPidFile, 'utf8').trim().split(':')[1] ?? '', 10)
        expect(syncGrandchildPid).toBeGreaterThan(0)
        await expect.poll(() => syncLeader.exitCode, { timeout: 2_000 }).toBe(0)
        expect(isProcessGroupAlive(syncPgid)).toBe(true)

        stopProcessGroupSync(syncPgid, 120)
        syncLeader.stdout.destroy()
        syncLeader.stderr.destroy()
        expect(isProcessGroupAlive(syncPgid)).toBe(false)
        expect(() => {
          process.kill(syncGrandchildPid, 0)
        }).toThrow()
      } finally {
        syncLeader.stdout.destroy()
        syncLeader.stderr.destroy()
        await stopProcessGroup(syncPgid, 200)
      }

      // 2. 异步受追踪辅助进程正常清理：组长退出、孙进程持开 stdout 且忽略 SIGTERM -> env.stop() 升级 SIGKILL 杀净并通过
      const baseRunId = resolveBaseRunId()
      const okRunId = buildProbeRunId(baseRunId, 'r2b4ok')
      const okPidFile = resolve(sandboxDir, 'async-ok-pids.txt')
      const okEnv = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_probe',
        runId: okRunId,
        processOps: {
          graceTimeoutMs: 120,
          sigkillWaitTimeoutMs: 500,
        },
      })
      let okHelperPgid: number | null = null
      let okGrandchildPid: number | null = null
      try {
        const helperScriptOk = [
          "const { spawn } = require('node:child_process');",
          "const { writeFileSync } = require('node:fs');",
          'const gc = spawn(',
          '  process.execPath,',
          "  ['-e', \"process.on('SIGTERM', () => {}); setInterval(() => {}, 10_000);\"],",
          "  { stdio: ['ignore', 'inherit', 'inherit'] },",
          ');',
          `writeFileSync(${JSON.stringify(okPidFile)}, String(process.pid) + ':' + String(gc.pid));`,
          'process.exit(0);',
        ].join(' ')
        const inflightOk = okEnv.runTrackedHelperScript(helperScriptOk).catch(() => undefined)

        await expect
          .poll(() => (existsSync(okPidFile) ? readFileSync(okPidFile, 'utf8').trim() : ''), { timeout: 3_000 })
          .toMatch(/^\d+:\d+$/)
        const okParts = readFileSync(okPidFile, 'utf8').trim().split(':')
        okHelperPgid = Number.parseInt(okParts[0] ?? '', 10)
        okGrandchildPid = Number.parseInt(okParts[1] ?? '', 10)
        expect(okHelperPgid).toBeGreaterThan(0)
        expect(okGrandchildPid).toBeGreaterThan(0)

        await okEnv.stop()
        await inflightOk

        expect(isProcessGroupAlive(okHelperPgid)).toBe(false)
        const verifiedOkGcPid = okGrandchildPid
        expect(() => {
          process.kill(verifiedOkGcPid, 0)
        }).toThrow()
        const okClean = runE2EDbAssertClean(okRunId)
        expect(okClean.status, okClean.output).toBe(0)
      } finally {
        await stopProcessGroup(okHelperPgid, 300)
        await stopProcessGroup(okEnv.frontendPid, 300)
        await stopProcessGroup(okEnv.backendPid, 300)
        runE2EDbCleanup(baseRunId)
      }

      // 3. 模拟不可杀残留且孙进程持续持开 stdout/stderr：env.stop() 必须在 < 5s 内有界失败返回，绝不因未关闭管道无限挂死
      const survRunId = buildProbeRunId(baseRunId, 'r2b4sv')
      const survPidFile = resolve(sandboxDir, 'async-surv-pids.txt')
      let unkillableHelperPgid: number | null = null
      const survEnv = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_probe',
        runId: survRunId,
        processOps: {
          isAlive: (pgid) => isProcessGroupAlive(pgid),
          sendSignal: (pgid, sig) => {
            if (unkillableHelperPgid !== null && pgid === unkillableHelperPgid) {
              return
            }
            try {
              process.kill(-pgid, sig)
            } catch {
              // 忽略已退出进程组
            }
          },
          graceTimeoutMs: 120,
          sigkillWaitTimeoutMs: 120,
        },
      })
      let realSurvHelperPgid: number | null = null
      try {
        const helperScriptSurv = [
          "const { spawn } = require('node:child_process');",
          "const { writeFileSync } = require('node:fs');",
          'const gc = spawn(',
          '  process.execPath,',
          "  ['-e', \"process.on('SIGTERM', () => {}); setInterval(() => {}, 10_000);\"],",
          "  { stdio: ['ignore', 'inherit', 'inherit'] },",
          ');',
          `writeFileSync(${JSON.stringify(survPidFile)}, String(process.pid) + ':' + String(gc.pid));`,
          'process.exit(0);',
        ].join(' ')
        const inflightSurv = survEnv.runTrackedHelperScript(helperScriptSurv).catch((err: unknown) => err)

        await expect
          .poll(() => (existsSync(survPidFile) ? readFileSync(survPidFile, 'utf8').trim() : ''), { timeout: 3_000 })
          .toMatch(/^\d+:\d+$/)
        const survParts = readFileSync(survPidFile, 'utf8').trim().split(':')
        realSurvHelperPgid = Number.parseInt(survParts[0] ?? '', 10)
        expect(realSurvHelperPgid).toBeGreaterThan(0)
        unkillableHelperPgid = realSurvHelperPgid

        const startedAt = Date.now()
        await expect(survEnv.stop()).rejects.toThrow(/停止 E2E 环境时发生错误[\s\S]*未返回 ESRCH/)
        const elapsedMs = Date.now() - startedAt
        const boundedStopLimitMs = process.env.CI ? 15_000 : 5_000
        expect(elapsedMs).toBeLessThan(boundedStopLimitMs)

        const detachedOutcome = await inflightSurv
        expect(detachedOutcome).toBeInstanceOf(Error)
        expect(isProcessGroupAlive(realSurvHelperPgid)).toBe(true)

        const survClean = runE2EDbAssertClean(survRunId)
        expect(survClean.status, survClean.output).toBe(0)
      } finally {
        unkillableHelperPgid = null
        await stopProcessGroup(realSurvHelperPgid, 500)
        await stopProcessGroup(survEnv.frontendPid, 300)
        await stopProcessGroup(survEnv.backendPid, 300)
        if (realSurvHelperPgid !== null) {
          expect(isProcessGroupAlive(realSurvHelperPgid)).toBe(false)
        }
        runE2EDbCleanup(baseRunId)
      }
    } finally {
      rmSync(sandboxDir, { recursive: true, force: true })
    }
  })
})

test.describe('B3 回归：启动即流式按行落盘、跨 chunk 完整行脱敏与提前退出诊断留存', () => {
  test('实时流式落盘：子命令退出前磁盘日志已可读到实时输出，且跨 chunk 敏感凭据完整脱敏零明文泄露', async () => {
    const sandboxDir = mkdtempSync(resolve(tmpdir(), 'zghmvp-b3-stream-'))
    const logPath = resolve(sandboxDir, 'e2e-diagnostics', 'e2e-run.log')
    const testResultsDir = resolve(sandboxDir, 'test-results')
    const reportDir = resolve(sandboxDir, 'playwright-report')

    try {
      const childScript = [
        "process.stdout.write('STREAMING_LINE_BEFORE_EXIT\\n');",
        // 将数据库密码与 TOKEN_SIGNING_KEY 分别拆成两个延迟 chunk 写入，验证按完整行脱敏
        "process.stderr.write('postgresql+psycopg://postgres:Super');",
        'setTimeout(() => {',
        "  process.stderr.write('SecretSplitPass@localhost:5432/postgres\\n');",
        "  process.stdout.write('TOKEN_SIGNING_');",
        '  setTimeout(() => {',
        "    process.stdout.write('KEY=0123456789abcdefSplitKey\\n');",
        "    process.stderr.write('初始密码（仅显示一次）：SplitOneTime');",
        '    setTimeout(() => {',
        "      process.stderr.write('Secret#99\\n');",
        '      process.exit(17);',
        '    }, 150);',
        '  }, 150);',
        '}, 400);',
      ].join(' ')

      const runner = spawn(process.execPath, [RUNNER_SCRIPT, '--', process.execPath, '-e', childScript], {
        cwd: FRONTEND_DIR,
        env: {
          ...process.env,
          E2E_DIAGNOSTICS_LOG_PATH: logPath,
          E2E_TEST_RESULTS_DIR: testResultsDir,
          E2E_REPORT_DIR: reportDir,
        },
        stdio: ['ignore', 'pipe', 'pipe'],
      })

      // 在子进程尚未退出时，磁盘日志文件已实时可读到第一行输出
      await expect
        .poll(() => (existsSync(logPath) ? readFileSync(logPath, 'utf8') : ''), { timeout: 3_000, intervals: [30] })
        .toContain('STREAMING_LINE_BEFORE_EXIT')
      expect(runner.exitCode).toBeNull()

      const exitCode = await new Promise<number | null>((resolveExit) => {
        runner.once('close', (code) => {
          resolveExit(code)
        })
      })
      expect(exitCode).toBe(17)

      const finalLog = readFileSync(logPath, 'utf8')
      expect(finalLog).toContain('STREAMING_LINE_BEFORE_EXIT')
      expect(finalLog).toContain('postgresql+psycopg://postgres:***@localhost:5432/postgres')
      expect(finalLog).toContain('TOKEN_SIGNING_KEY=***')
      expect(finalLog).toContain('初始密码（仅显示一次）： ***')
      expect(finalLog).not.toContain('SuperSecretSplitPass')
      expect(finalLog).not.toContain('0123456789abcdefSplitKey')
      expect(finalLog).not.toContain('SplitOneTimeSecret#99')
    } finally {
      rmSync(sandboxDir, { recursive: true, force: true })
    }
  })

  test('模拟 Playwright 提前退出（无效参数导致未生成报告）：仍保留非 0 退出码并产出诊断日志', () => {
    const sandboxDir = mkdtempSync(resolve(tmpdir(), 'zghmvp-b3-pw-exit-'))
    const logPath = resolve(sandboxDir, 'e2e-diagnostics', 'e2e-run.log')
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
            E2E_DIAGNOSTICS_LOG_PATH: logPath,
            E2E_TEST_RESULTS_DIR: testResultsDir,
            E2E_REPORT_DIR: reportDir,
          },
          encoding: 'utf8',
        },
      )

      expect(result.status).not.toBe(0)
      expect(existsSync(logPath)).toBe(true)
      const logContent = readFileSync(logPath, 'utf8')
      expect(logContent).toContain('unknown option')
    } finally {
      rmSync(sandboxDir, { recursive: true, force: true })
    }
  })
})
