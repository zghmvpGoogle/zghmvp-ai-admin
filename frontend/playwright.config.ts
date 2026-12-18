import { defineConfig, devices } from '@playwright/test'

// 本地默认使用已安装的 Chrome（channel='chrome'）；若仅安装了 Google Chrome for Testing，
// 可通过 PLAYWRIGHT_CHANNEL=chromium 显式指定（本机严禁运行 playwright install，且保持 workers=1）。
const channel = process.env.PLAYWRIGHT_CHANNEL?.trim() || (process.env.CI ? undefined : 'chrome')
const brandThemePort = process.env.PLAYWRIGHT_BRAND_THEME_PORT?.trim() || '5173'
const brandThemeBaseURL = `http://localhost:${brandThemePort}`

export default defineConfig({
  testDir: './e2e',
  forbidOnly: !!process.env.CI,
  retries: 0,
  workers: 1,
  reporter: [['list'], ['html', { open: 'never', outputFolder: 'playwright-report' }]],
  use: {
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [
    {
      name: 'chromium',
      testIgnore: [
        // 全栈端到端规格（真实后端 + PostgreSQL 18）由下方各业务领域项目独立运行
        /\/(?:platform-auth|fullstack-harness-resilience|tenant-provisioning|org-auth|settings-profile-dictionaries|sse-tasks-files-audit|notifications-announcements|governance-approvals-support|ai-capabilities|service-accounts|access-reviews-and-multipart|data-sources|analysis-canvas|analysis-policy-and-export|phase2-professional-deliverables|q4-01-three-scenarios|bl030-formal-exports|bl032c-crdt-collab|bl055-bl056-governance-and-export)\.spec\.ts$/,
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
      name: 'analysis-canvas-e2e',
      testMatch:
        /\/(?:analysis-canvas|analysis-policy-and-export|phase2-professional-deliverables|q4-01-three-scenarios|bl030-formal-exports|bl032c-crdt-collab|bl055-bl056-governance-and-export)\.spec\.ts$/,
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
  ],
  webServer: {
    command: `pnpm exec vite --host localhost --port ${brandThemePort} --strictPort --bypass-lock`,
    url: `${brandThemeBaseURL}/e2e/brand-theme-harness.html`,
    reuseExistingServer: !process.env.CI,
    stdout: 'pipe',
    stderr: 'pipe',
  },
})
