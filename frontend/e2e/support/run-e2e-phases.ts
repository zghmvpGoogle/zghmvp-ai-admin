import { spawn } from 'node:child_process'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { requireLsof } from './bound-service.ts'

// 全仓 E2E 分两段运行（pnpm test:e2e）：先按配置的 worker 数并行跑可隔离项目，再以单 worker 跑 CPU 密集的串行项目
// （见 playwright.config.ts 的 E2E_PHASE）。两段都必定执行，任一段失败整体即失败；各段的报告与产物目录分开保留。
// 不用 Playwright 项目依赖实现先后顺序：依赖项目失败会让后段用例整组跳过、失去结果。

const FRONTEND_DIR = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')

export const E2E_PHASES = ['parallel', 'serial'] as const
export type E2EPhase = (typeof E2E_PHASES)[number]

export type PhaseRunner = (phase: E2EPhase, args: readonly string[]) => Promise<number>

export function phaseJsonOutputName(base: string | undefined, phase: E2EPhase): string | undefined {
  if (base === undefined || base.trim() === '') {
    return undefined
  }
  return base.endsWith('.json') ? `${base.slice(0, -'.json'.length)}-${phase}.json` : `${base}-${phase}`
}

/** 依次执行两段并汇总退出码：每段都执行，返回第一个非 0 的退出码。 */
export async function runE2EPhases(args: readonly string[], runPhase: PhaseRunner): Promise<number> {
  if (args.some((arg) => arg === '--project' || arg.startsWith('--project='))) {
    throw new Error(
      'pnpm test:e2e 是全量分段运行，不接受 --project；按项目运行请用 pnpm exec playwright test --project=<项目>',
    )
  }
  let exitCode = 0
  for (const phase of E2E_PHASES) {
    const phaseExit = await runPhase(phase, args)
    if (exitCode === 0 && phaseExit !== 0) {
      exitCode = phaseExit
    }
  }
  return exitCode
}

function spawnPlaywrightPhase(phase: E2EPhase, args: readonly string[]): Promise<number> {
  return new Promise((resolveExit) => {
    const env: NodeJS.ProcessEnv = { ...process.env, E2E_PHASE: phase }
    const jsonOutput = phaseJsonOutputName(process.env.PLAYWRIGHT_JSON_OUTPUT_NAME, phase)
    if (jsonOutput !== undefined) {
      env.PLAYWRIGHT_JSON_OUTPUT_NAME = jsonOutput
    }
    process.stdout.write(`[e2e-phases] 开始 ${phase} 段\n`)
    const child = spawn('pnpm', ['exec', 'playwright', 'test', ...args], { cwd: FRONTEND_DIR, env, stdio: 'inherit' })
    const forward = (signal: NodeJS.Signals): void => {
      child.kill(signal)
    }
    process.on('SIGINT', forward)
    process.on('SIGTERM', forward)
    child.once('error', (error) => {
      process.stderr.write(`[e2e-phases] ${phase} 段启动失败：${error.message}\n`)
    })
    child.once('close', (code, signal) => {
      process.off('SIGINT', forward)
      process.off('SIGTERM', forward)
      process.stdout.write(`[e2e-phases] ${phase} 段结束：exit=${String(code)} signal=${String(signal)}\n`)
      if (signal !== null) {
        // 被中断时不再启动下一段
        process.exit(128)
      }
      resolveExit(code ?? 1)
    })
  })
}

if (import.meta.main) {
  requireLsof()
  process.exitCode = await runE2EPhases(process.argv.slice(2), spawnPlaywrightPhase)
}
