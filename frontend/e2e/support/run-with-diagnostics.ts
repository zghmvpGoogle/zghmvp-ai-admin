import { spawn } from 'node:child_process'
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const SUPPORT_DIR = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(SUPPORT_DIR, '..', '..')
const DEFAULT_TEST_RESULTS_DIR = resolve(FRONTEND_DIR, 'test-results')
const DEFAULT_REPORT_DIR = resolve(FRONTEND_DIR, 'playwright-report')

export function redactDiagnosticOutput(input: string): string {
  return input
    .replaceAll(/(postgresql(?:\+psycopg)?:\/\/[^:/@\s]+:)[^@\s]+@/g, '$1***@')
    .replaceAll(/(TOKEN_SIGNING_KEY|PASSWORD)\s*[=:]\s*[^\s]+/gi, '$1=***')
    .replaceAll(/((?:初始密码|临时密码)[^：:\r\n]*[：:])\s*[^\s]+/g, '$1 ***')
}

function parseCommandArgs(argv: readonly string[]): { command: string; args: string[] } {
  const separatorIndex = argv.indexOf('--')
  const rawArgs = separatorIndex >= 0 ? argv.slice(separatorIndex + 1) : [...argv]
  const [command, ...args] = rawArgs
  if (!command) {
    throw new Error('用法: node e2e/support/run-with-diagnostics.ts -- <command> [args...]')
  }
  return { command, args }
}

async function main(): Promise<void> {
  const { command, args } = parseCommandArgs(process.argv.slice(2))
  const testResultsDir = process.env.E2E_TEST_RESULTS_DIR?.trim() || DEFAULT_TEST_RESULTS_DIR
  const reportDir = process.env.E2E_REPORT_DIR?.trim() || DEFAULT_REPORT_DIR
  const logsDir = resolve(testResultsDir, 'e2e-logs')

  mkdirSync(logsDir, { recursive: true })
  mkdirSync(reportDir, { recursive: true })

  const tempDir = mkdtempSync(resolve(tmpdir(), 'zghmvp-e2e-runner-'))
  const tempLogPath = resolve(tempDir, 'playwright-runner.log')
  const chunks: string[] = []

  const appendChunk = (chunk: Buffer, targetStream: NodeJS.WriteStream): void => {
    const redacted = redactDiagnosticOutput(chunk.toString('utf8'))
    chunks.push(redacted)
    targetStream.write(redacted)
  }

  let exitCode: number
  try {
    exitCode = await new Promise<number>((resolveExit) => {
      const child = spawn(command, args, {
        cwd: FRONTEND_DIR,
        env: process.env,
        stdio: ['inherit', 'pipe', 'pipe'],
      })

      const forwardSignal = (signal: NodeJS.Signals): void => {
        if (child.exitCode === null && child.signalCode === null) {
          child.kill(signal)
        }
      }
      const onSigInt = (): void => {
        forwardSignal('SIGINT')
      }
      const onSigTerm = (): void => {
        forwardSignal('SIGTERM')
      }
      process.on('SIGINT', onSigInt)
      process.on('SIGTERM', onSigTerm)

      const cleanupListeners = (): void => {
        process.off('SIGINT', onSigInt)
        process.off('SIGTERM', onSigTerm)
      }

      child.stdout.on('data', (chunk: Buffer) => {
        appendChunk(chunk, process.stdout)
      })
      child.stderr.on('data', (chunk: Buffer) => {
        appendChunk(chunk, process.stderr)
      })
      child.once('error', (error) => {
        cleanupListeners()
        const message = `[e2e-runner] 启动命令失败：${redactDiagnosticOutput(error.message)}\n`
        chunks.push(message)
        process.stderr.write(message)
        resolveExit(1)
      })
      child.once('close', (code, signal) => {
        cleanupListeners()
        if (signal !== null) {
          const message = `[e2e-runner] 命令因信号终止：${signal}\n`
          chunks.push(message)
          process.stderr.write(message)
          resolveExit(128)
          return
        }
        resolveExit(code ?? 1)
      })
    })
  } finally {
    const finalContent = chunks.length > 0 ? chunks.join('') : '[e2e-runner] 命令退出时未产生标准输出或错误输出。\n'
    writeFileSync(tempLogPath, finalContent, 'utf8')
    mkdirSync(logsDir, { recursive: true })
    mkdirSync(reportDir, { recursive: true })
    copyFileSync(tempLogPath, resolve(logsDir, 'playwright-runner.log'))
    rmSync(tempDir, { recursive: true, force: true })
  }

  process.exitCode = exitCode
}

void main()
