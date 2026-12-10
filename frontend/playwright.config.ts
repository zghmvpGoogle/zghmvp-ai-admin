import { randomInt } from 'node:crypto'

import { defineConfig, devices, type Project } from '@playwright/test'

const channel = process.env.PLAYWRIGHT_CHANNEL?.trim() || (process.env.CI ? undefined : 'chrome')
const brandThemePort = process.env.PLAYWRIGHT_BRAND_THEME_PORT?.trim() || '5173'
const brandThemeBaseURL = `http://localhost:${brandThemePort}`

// 并行 worker 的端口区段基址：主进程每轮随机选定并写入环境变量，worker 继承同一个值；每个并行槽位独占其后 100 个端口
// （见 e2e/support/fullstack-harness.ts 的 allocateFreePort）。区段整体低于 macOS 临时端口区（49152 起）
process.env.E2E_PORT_BASE ??= String(20_000 + randomInt(0, 190) * 100)

// 串行收尾项目：org-auth-e2e 场景 5 经服务层逐条补足 2005 名员工（单进程 CPU 密集，空闲时约 60 秒），
// 与其他项目并行时 CPU 争用会把它推过 120 秒用例预算。它依赖其余全部项目，等它们结束后独占机器运行，不放宽预算。
// 依赖项目有失败时它会被跳过（整轮已失败）；单独跑它用 --project=org-auth-e2e --no-deps。
const SERIAL_TAIL_PROJECT = 'org-auth-e2e'

function withSerialTail(projects: Project[]): Project[] {
  const others = projects.flatMap((project) =>
    project.name !== undefined && project.name !== SERIAL_TAIL_PROJECT ? [project.name] : [],
  )
  return projects.map((project) =>
    project.name === SERIAL_TAIL_PROJECT ? { ...project, dependencies: others } : project,
  )
}

export default defineConfig({
  testDir: './e2e',
  forbidOnly: !!process.env.CI,
  retries: 0,
  // 各全栈项目在 worker 级夹具内自建临时平台库与租户库、随机端口与存储目录，运行标识按 worker 细分
  // （见 resolveWorkerScopedRunId），可按项目并行；串行排障用 --workers=1。并行度按本机实测选定，
  // CI（GitHub Actions）上没有验证过并行，保持串行
  workers: process.env.CI ? 1 : 4,
  reporter: [['list'], ['html', { open: 'never', outputFolder: 'playwright-report' }]],
  use: {
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: withSerialTail([
    {
      name: 'chromium',
      testIgnore: [
        // 全栈端到端规格（真实后端 + PostgreSQL 18）由下方各业务领域项目独立运行
        /\/(?:platform-auth|fullstack-harness-resilience|tenant-provisioning|org-auth|settings-profile-dictionaries|sse-tasks-files-audit|notifications-announcements|governance-approvals-support|ai-capabilities|service-accounts|access-reviews-and-multipart|data-sources|assessment-fullchain)\.spec\.ts$/,
        /\/modal-centering-and-responsive\.spec\.ts$/,
        /\/prod-stack\//,
      ],
      use: {
        ...devices['Desktop Chrome'],
        baseURL: brandThemeBaseURL,
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'platform-auth-e2e',
      testMatch: /\/(?:platform-auth|fullstack-harness-resilience)\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'tenant-provisioning-e2e',
      testMatch: /\/tenant-provisioning\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'org-auth-e2e',
      testMatch: /\/org-auth\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'settings-e2e',
      testMatch: /\/settings-profile-dictionaries\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'tasks-files-audit-e2e',
      testMatch: /\/sse-tasks-files-audit\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'notifications-e2e',
      testMatch: /\/notifications-announcements\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'governance-e2e',
      testMatch: /\/governance-approvals-support\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'ai-e2e',
      testMatch: /\/ai-capabilities\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'service-accounts-e2e',
      testMatch: /\/service-accounts\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'access-reviews-multipart-e2e',
      testMatch: /\/access-reviews-and-multipart\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'data-sources-e2e',
      testMatch: /\/data-sources\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'assessment-e2e',
      testMatch: /\/assessment-fullchain\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'layout-e2e',
      testMatch: /\/modal-centering-and-responsive\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
  ]),
  webServer: {
    command: `pnpm exec vite --host localhost --port ${brandThemePort} --strictPort`,
    url: `${brandThemeBaseURL}/e2e/brand-theme-harness.html`,
    reuseExistingServer: !process.env.CI,
    stdout: 'pipe',
    stderr: 'pipe',
  },
})
