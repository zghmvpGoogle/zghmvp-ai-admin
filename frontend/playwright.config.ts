import { defineConfig, devices, type Project } from '@playwright/test'

const channel = process.env.PLAYWRIGHT_CHANNEL?.trim() || (process.env.CI ? undefined : 'chrome')
const brandThemePort = process.env.PLAYWRIGHT_BRAND_THEME_PORT?.trim() || '5173'
const brandThemeBaseURL = `http://localhost:${brandThemePort}`

// 全仓 E2E 分两段（pnpm test:e2e 经 e2e/support/run-e2e-phases.ts 依次执行，两段都必定运行）：
// - parallel：各全栈项目在 worker 级夹具内自建临时库、按实际绑定分配端口、独立存储与 Vite 缓存目录，可按项目并行；
// - serial：org-auth-e2e 场景 5 经服务层逐条补足 2005 名员工（单进程 CPU 密集，空闲时约 60 秒），与其他项目并行时
//   CPU 争用会把它推过 120 秒用例预算，单独以 1 个 worker 运行，不放宽预算。
// 不设 E2E_PHASE（直接 pnpm exec playwright test …）时包含全部项目，供按项目或文件排障。
const SERIAL_PHASE_PROJECTS: readonly string[] = ['org-auth-e2e']
const phase = process.env.E2E_PHASE?.trim() || undefined
if (phase !== undefined && phase !== 'parallel' && phase !== 'serial') {
  throw new Error(`无效的 E2E_PHASE：${phase}（只允许 parallel 或 serial）`)
}

function selectPhaseProjects(projects: Project[]): Project[] {
  if (phase === undefined) {
    return projects
  }
  return projects.filter((project) => SERIAL_PHASE_PROJECTS.includes(project.name ?? '') === (phase === 'serial'))
}

// 并行度按本机实测选定；CI（GitHub Actions）上没有验证过并行，保持串行
const workers = process.env.CI || phase === 'serial' ? 1 : 4
const phaseDir = phase === undefined ? '' : `/${phase}`

export default defineConfig({
  testDir: './e2e',
  forbidOnly: !!process.env.CI,
  retries: 0,
  workers,
  outputDir: `test-results${phaseDir}`,
  reporter: [['list'], ['html', { open: 'never', outputFolder: `playwright-report${phaseDir}` }]],
  use: {
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: selectPhaseProjects([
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
