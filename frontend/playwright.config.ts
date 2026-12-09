import { defineConfig, devices } from '@playwright/test'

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
        /\/(?:slice(?:1|2|3a)|s3b|s4|s5a|s5b|s6|v2-pack2|v2-pack3|v2-pack4|v2-assessment)-[^/]+\.spec\.ts$/,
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
      name: 'slice1-e2e',
      testMatch: /\/slice1-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'slice2-e2e',
      testMatch: /\/slice2-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'slice3a-e2e',
      testMatch: /\/slice3a-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 's4-e2e',
      testMatch: /\/s4-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 's5a-e2e',
      testMatch: /\/s5a-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 's5b-e2e',
      testMatch: /\/s5b-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 's3b-e2e',
      testMatch: /\/s3b-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 's6-e2e',
      testMatch: /\/s6-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'v2-pack2-e2e',
      testMatch: /\/v2-pack2-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'v2-pack3-e2e',
      testMatch: /\/v2-pack3-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'v2-pack4-e2e',
      testMatch: /\/v2-pack4-[^/]+\.spec\.ts$/,
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
      },
    },
    {
      name: 'v2-assessment-e2e',
      testMatch: /\/v2-assessment-[^/]+\.spec\.ts$/,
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
    command: `pnpm exec vite --host localhost --port ${brandThemePort} --strictPort`,
    url: `${brandThemeBaseURL}/e2e/brand-theme-harness.html`,
    reuseExistingServer: !process.env.CI,
    stdout: 'pipe',
    stderr: 'pipe',
  },
})
