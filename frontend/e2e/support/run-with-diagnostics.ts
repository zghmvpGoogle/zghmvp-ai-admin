import { spawn } from 'node:child_process'
import { closeSync, mkdirSync, openSync, writeSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { StringDecoder } from 'node:string_decoder'
import { fileURLToPath } from 'node:url'

const SUPPORT_DIR = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(SUPPORT_DIR, '..', '..')
const DEFAULT_DIAGNOSTICS_LOG_PATH = resolve(FRONTEND_DIR, 'e2e-diagnostics', 'e2e-run.log')
const DEFAULT_TEST_RESULTS_DIR = resolve(FRONTEND_DIR, 'test-results')
const DEFAULT_REPORT_DIR = resolve(FRONTEND_DIR, 'playwright-report')

export function redactDiagnosticOutput(input: string): string {
  return input
    .replaceAll(/(postgresql(?:\+psycopg)?:\/\/[^:/@\s]+:)[^@\s]+@/g, '$1***@')
    .replaceAll(/(TOKEN_SIGNING_KEY|CONFIG_ENCRYPTION_KEY|PASSWORD)\s*[=:]\s*[^\s]+/gi, '$1=***')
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

interface LineBufferedWriter {
  push: (chunk: Buffer) => void
  flush: () => void
}

function createLineBufferedRedactingWriter(logFd: number, targetStream: NodeJS.WriteStream): LineBufferedWriter {
  const decoder = new StringDecoder('utf8')
  let pending = ''

  const emitLine = (rawLine: string): void => {
    const redacted = redactDiagnosticOutput(rawLine)
    writeSync(logFd, redacted, undefined, 'utf8')
    targetStream.write(redacted)
  }

  return {
    push(chunk: Buffer): void {
      pending += decoder.write(chunk)
      let newlineIndex = pending.indexOf('\n')
      while (newlineIndex >= 0) {
        const completeLine = pending.slice(0, newlineIndex + 1)
        pending = pending.slice(newlineIndex + 1)
        emitLine(completeLine)
        newlineIndex = pending.indexOf('\n')
      }
    },
    flush(): void {
      pending += decoder.end()
      if (pending.length > 0) {
        emitLine(pending)
        pending = ''
      }
    },
  }
}

async function main(): Promise<void> {
  const { command, args } = parseCommandArgs(process.argv.slice(2))
  const diagnosticsLogPath = process.env.E2E_DIAGNOSTICS_LOG_PATH?.trim() || DEFAULT_DIAGNOSTICS_LOG_PATH
  const testResultsDir = process.env.E2E_TEST_RESULTS_DIR?.trim() || DEFAULT_TEST_RESULTS_DIR
  const reportDir = process.env.E2E_REPORT_DIR?.trim() || DEFAULT_REPORT_DIR

  mkdirSync(dirname(diagnosticsLogPath), { recursive: true })
  mkdirSync(testResultsDir, { recursive: true })
  mkdirSync(reportDir, { recursive: true })

  // 启动即打开独立路径日志句柄，每收齐完整行脱敏后立即同步落盘，不受 Playwright 清空 test-results 影响
  const logFd = openSync(diagnosticsLogPath, 'w')
  const stdoutWriter = createLineBufferedRedactingWriter(logFd, process.stdout)
  const stderrWriter = createLineBufferedRedactingWriter(logFd, process.stderr)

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
        stdoutWriter.push(chunk)
      })
      child.stderr.on('data', (chunk: Buffer) => {
        stderrWriter.push(chunk)
      })
      child.once('error', (error) => {
        cleanupListeners()
        const message = `[e2e-runner] 启动命令失败：${redactDiagnosticOutput(error.message)}\n`
        writeSync(logFd, message, undefined, 'utf8')
        process.stderr.write(message)
        resolveExit(1)
      })
      child.once('close', (code, signal) => {
        cleanupListeners()
        stdoutWriter.flush()
        stderrWriter.flush()
        if (signal !== null) {
          const message = `[e2e-runner] 命令因信号终止：${signal}\n`
          writeSync(logFd, message, undefined, 'utf8')
          process.stderr.write(message)
          resolveExit(128)
          return
        }
        resolveExit(code ?? 1)
      })
    })
  } finally {
    stdoutWriter.flush()
    stderrWriter.flush()
    closeSync(logFd)
    mkdirSync(testResultsDir, { recursive: true })
    mkdirSync(reportDir, { recursive: true })
  }

  process.exitCode = exitCode
}

void main()
