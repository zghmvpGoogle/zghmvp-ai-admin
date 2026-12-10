import { startFullstackEnv } from './fullstack-harness.ts'

const mode = process.argv[2]
const runId = process.argv[3]

if ((mode !== 'running' && mode !== 'teardown') || !runId) {
  process.stderr.write('用法: harness-sigterm-probe.ts <running|teardown> <runId>\n')
  process.exit(2)
}

async function main(): Promise<void> {
  if (mode === 'running') {
    const env = await startFullstackEnv({
      dbPrefix: 'zghmvp_e2e_probe',
      warmFrontend: false,
      runId,
    })
    process.stdout.write(
      `${JSON.stringify({
        event: 'READY',
        databaseName: env.databaseName,
        runId: env.runId,
        backendPid: env.backendPid,
        frontendPid: env.frontendPid,
      })}\n`,
    )
    // 保持事件循环活跃直到收到外部 SIGTERM
    await new Promise<void>(() => {
      setInterval(() => {}, 10_000)
    })
    return
  }

  let startedInfo: {
    databaseName: string
    runId: string
    backendPid: number
    frontendPid: number
  } | null = null

  const env = await startFullstackEnv({
    dbPrefix: 'zghmvp_e2e_probe',
    warmFrontend: false,
    runId,
    beforeDropDatabase: async () => {
      if (startedInfo !== null) {
        process.stdout.write(
          `${JSON.stringify({
            event: 'BEFORE_DROP',
            ...startedInfo,
          })}\n`,
        )
      }
      // 模拟 teardown 已开始、尚未执行删库时被外部 SIGTERM 中断（保持事件循环活跃模拟在途清理）
      await new Promise<void>(() => {
        setInterval(() => {}, 10_000)
      })
    },
  })
  startedInfo = {
    databaseName: env.databaseName,
    runId: env.runId,
    backendPid: env.backendPid,
    frontendPid: env.frontendPid,
  }
  await env.stop()
}

void main()
