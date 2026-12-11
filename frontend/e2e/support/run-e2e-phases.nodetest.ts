// node --test 运行（pnpm test:e2e-support）
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { dirname, resolve } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

import { phaseJsonOutputName, runE2EPhases, type E2EPhase } from './run-e2e-phases.ts'

const FRONTEND_DIR = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')

interface ListedSuite {
  specs?: Array<{ tests?: Array<{ projectName: string }> }>
  suites?: ListedSuite[]
}

/** 用真实配置列出某段（或不分段）会执行的用例所属项目，每个用例一项。 */
function listProjects(phase: E2EPhase | undefined): string[] {
  const env: NodeJS.ProcessEnv = { ...process.env }
  delete env.E2E_PHASE
  if (phase !== undefined) {
    env.E2E_PHASE = phase
  }
  const result = spawnSync('pnpm', ['exec', 'playwright', 'test', '--list', '--reporter=json'], {
    cwd: FRONTEND_DIR,
    env,
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
  })
  assert.equal(result.status, 0, result.stderr)
  const report = JSON.parse(result.stdout) as { suites: ListedSuite[] }
  const projects: string[] = []
  const walk = (suite: ListedSuite): void => {
    for (const spec of suite.specs ?? []) {
      for (const t of spec.tests ?? []) {
        projects.push(t.projectName)
      }
    }
    for (const child of suite.suites ?? []) {
      walk(child)
    }
  }
  report.suites.forEach(walk)
  return projects.sort()
}

void test('并行段失败时串行段照常执行，整体退出码取第一个失败', async () => {
  const calls: Array<[E2EPhase, readonly string[]]> = []
  const exitCode = await runE2EPhases(['--workers=2'], (phase, args) => {
    calls.push([phase, args])
    return Promise.resolve(phase === 'parallel' ? 1 : 0)
  })
  assert.equal(exitCode, 1)
  assert.deepEqual(calls, [
    ['parallel', ['--workers=2']],
    ['serial', ['--workers=2']],
  ])
})

void test('串行段失败同样使整体失败', async () => {
  assert.equal(await runE2EPhases([], (phase) => Promise.resolve(phase === 'serial' ? 2 : 0)), 2)
})

void test('全量分段运行拒绝 --project 筛选', async () => {
  await assert.rejects(
    runE2EPhases(['--project=org-auth-e2e'], () => Promise.resolve(0)),
    /不接受 --project/,
  )
})

void test('各段 JSON 报告分开命名', () => {
  assert.equal(phaseJsonOutputName('/tmp/report.json', 'serial'), '/tmp/report-serial.json')
  assert.equal(phaseJsonOutputName(undefined, 'parallel'), undefined)
})

void test('项目之间没有依赖：任一项目失败都不会让其他项目整组跳过', async () => {
  const { default: config } = await import('../../playwright.config.ts')
  assert.ok((config.projects ?? []).length > 0)
  for (const project of config.projects ?? []) {
    assert.deepEqual(project.dependencies ?? [], [], `项目 ${String(project.name)} 声明了依赖`)
  }
})

void test('没有全局 webServer：品牌主题 Vite 由用到它的项目按 worker 启动，不会卡住与它无关的段', async () => {
  const { default: config } = await import('../../playwright.config.ts')
  assert.equal(config.webServer, undefined)
})

void test('两段的用例互不重叠且合起来等于不分段的全部用例', () => {
  const all = listProjects(undefined)
  const parallel = listProjects('parallel')
  const serial = listProjects('serial')
  assert.ok(serial.length > 0)
  assert.ok(serial.every((name) => name === 'org-auth-e2e'))
  assert.ok(!parallel.includes('org-auth-e2e'))
  assert.deepEqual([...parallel, ...serial].sort(), all)
})
