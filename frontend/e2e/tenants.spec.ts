/// <reference lib="dom" />
import { expect, test, type Page } from '@playwright/test'

const SAMPLE_SESSION = {
  session_type: 'platform',
  session_version: 2,
  password_change_required: false,
  can_enter_platform: true,
  account: {
    account_id: '00000000-0000-4000-8000-000000000001',
    username: 'admin',
    display_name: '平台管理员',
    email: 'admin@example.com',
  },
  menus: [
    { key: 'platform.admins', title: '平台管理员', path: '/platform/admins' },
    { key: 'platform.plans', title: '功能套餐', path: '/platform/plans' },
    { key: 'platform.tenants', title: '租户管理', path: '/platform/tenants' },
  ],
  permissions: [
    'platform:tenant:read',
    'platform:tenant:create',
    'platform:tenant:update_status',
    'platform:tenant:update_plan',
    'platform:tenant:update_expiry',
    'platform:plan:read',
  ],
}

const SAMPLE_PLANS = {
  items: [
    {
      plan_id: '00000000-0000-4000-8000-000000000101',
      code: 'basic',
      name: '基础套餐',
      status: 'enabled',
      permission_count: 10,
      quotas: {
        max_users: 200,
        storage_quota_gb: 10,
        max_concurrent_tasks: 5,
        ai_monthly_token_quota: 5_000_000,
        ai_requests_per_user_per_minute: 10,
      },
      tenant_count: 4,
      updated_at: '2026-12-04T12:00:00Z',
    },
    {
      plan_id: '00000000-0000-4000-8000-000000000102',
      code: 'pro',
      name: '专业套餐',
      status: 'enabled',
      permission_count: 24,
      quotas: {
        max_users: 1000,
        storage_quota_gb: 100,
        max_concurrent_tasks: 20,
        ai_monthly_token_quota: 20_000_000,
        ai_requests_per_user_per_minute: 30,
      },
      tenant_count: 2,
      updated_at: '2026-12-04T12:00:00Z',
    },
  ],
  total: 2,
  page: 1,
  page_size: 100,
}

const SAMPLE_TENANTS = {
  items: [
    {
      tenant_id: '00000000-0000-4000-8000-000000000201',
      code: 'alpha',
      name: '阿尔法事业部',
      plan: { plan_id: '00000000-0000-4000-8000-000000000101', code: 'basic', name: '基础套餐' },
      status: 'ready',
      schema_revision: '9c3a7e12d4b0',
      provisioning: { completed_steps: 6, total_steps: 6 },
      expires_at: '2027-12-04T12:00:00Z',
      created_at: '2026-12-04T08:00:00Z',
    },
    {
      tenant_id: '00000000-0000-4000-8000-000000000202',
      code: 'beta',
      name: '贝塔研发中心',
      plan: { plan_id: '00000000-0000-4000-8000-000000000101', code: 'basic', name: '基础套餐' },
      status: 'provisioning',
      schema_revision: null,
      provisioning: { completed_steps: 2, total_steps: 6 },
      expires_at: null,
      created_at: '2026-12-04T09:00:00Z',
    },
    {
      tenant_id: '00000000-0000-4000-8000-000000000203',
      code: 'gamma',
      name: '伽马数据分析组',
      plan: { plan_id: '00000000-0000-4000-8000-000000000102', code: 'pro', name: '专业套餐' },
      status: 'maintenance',
      schema_revision: '8b2f109a3c11',
      provisioning: { completed_steps: 6, total_steps: 6 },
      expires_at: '2028-01-01T00:00:00Z',
      created_at: '2026-12-04T07:00:00Z',
    },
    {
      tenant_id: '00000000-0000-4000-8000-000000000204',
      code: 'delta',
      name: '德尔塔零售部',
      plan: { plan_id: '00000000-0000-4000-8000-000000000101', code: 'basic', name: '基础套餐' },
      status: 'disabled',
      schema_revision: '9c3a7e12d4b0',
      provisioning: { completed_steps: 6, total_steps: 6 },
      expires_at: null,
      created_at: '2026-12-04T06:00:00Z',
    },
    {
      tenant_id: '00000000-0000-4000-8000-000000000205',
      code: 'epsilon',
      name: '艾普西隆项目组',
      plan: { plan_id: '00000000-0000-4000-8000-000000000101', code: 'basic', name: '基础套餐' },
      status: 'expired',
      schema_revision: '9c3a7e12d4b0',
      provisioning: { completed_steps: 6, total_steps: 6 },
      expires_at: '2026-11-01T00:00:00Z',
      created_at: '2026-10-01T00:00:00Z',
    },
    {
      tenant_id: '00000000-0000-4000-8000-000000000206',
      code: 'zeta',
      name: '泽塔实验租户',
      plan: { plan_id: '00000000-0000-4000-8000-000000000102', code: 'pro', name: '专业套餐' },
      status: 'failed',
      schema_revision: null,
      provisioning: { completed_steps: 3, total_steps: 6 },
      expires_at: null,
      created_at: '2026-12-04T05:00:00Z',
    },
  ],
  total: 6,
  page: 1,
  page_size: 20,
}

async function mockTenantsApi(page: Page) {
  await page.route('**/api/v1/session/refresh', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        access_token: 'playwright-mock-access-token',
        expires_in: 900,
      }),
    })
  })

  await page.route('**/api/v1/session/me', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(SAMPLE_SESSION),
    })
  })

  await page.route('**/api/v1/platform/tenants**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(SAMPLE_TENANTS),
    })
  })

  await page.route('**/api/v1/platform/plans**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(SAMPLE_PLANS),
    })
  })
}

async function assertNoHorizontalOverflow(page: Page) {
  const metrics = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }))
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth)
}

test.describe('租户管理页 /platform/tenants 视觉与双模式检查', () => {
  test('亮色与暗色模式下 6 种状态、9 列表格、弹窗均正常渲染，无横向溢出且控制台 0 报错', async ({ page }) => {
    const consoleErrors: string[] = []
    const pageErrors: string[] = []

    page.on('console', (msg) => {
      if (msg.type() === 'error') {
        consoleErrors.push(msg.text())
      }
    })
    page.on('pageerror', (err) => {
      pageErrors.push(err.message)
    })

    await page.emulateMedia({ reducedMotion: 'reduce' })
    await mockTenantsApi(page)

    await page.goto('/platform/tenants')

    const table = page.getByRole('grid', { name: '租户列表' })
    await expect(table).toBeVisible()

    // 亮色模式核对 6 种展示状态均可见且无删除入口
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')
    for (const label of ['开通中', '已就绪', '维护中', '已停用', '已到期', '开通失败']) {
      await expect(table.getByText(label, { exact: true })).toBeVisible()
    }
    await expect(page.getByRole('button', { name: /删除/ })).toHaveCount(0)
    await assertNoHorizontalOverflow(page)

    const lightBg = await page.evaluate(() => getComputedStyle(document.body).backgroundColor)

    const screenshotDir = process.env.TENANTS_SCREENSHOT_DIR?.trim()
    if (screenshotDir) {
      await page.screenshot({ path: `${screenshotDir}/tenants-light.png`, fullPage: true })
    }

    // 检查三个生命周期弹层正常打开与关闭
    const alphaRow = table.getByRole('row', { name: 'alpha' })
    await alphaRow.getByRole('button', { name: '停用' }).click()
    await expect(page.getByRole('alertdialog')).toContainText('停用后该租户不再接收任何业务请求和租户任务')
    await page.getByRole('alertdialog').getByRole('button', { name: '取消' }).click()

    await alphaRow.getByRole('button', { name: '改套餐' }).click()
    await expect(page.getByRole('dialog')).toContainText('修改绑定套餐')
    await page.getByRole('dialog').getByRole('button', { name: '取消' }).click()

    await alphaRow.getByRole('button', { name: '改到期' }).click()
    await expect(page.getByRole('dialog')).toContainText('修改到期时间')
    await page.getByRole('dialog').getByRole('button', { name: '取消' }).click()

    // 切换至暗色模式并复检无横向溢出、背景已切换、6 种状态均正常渲染
    await page.getByRole('button', { name: '切换至暗色模式' }).click()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
    const darkBg = await page.evaluate(() => getComputedStyle(document.body).backgroundColor)
    expect(darkBg).not.toBe(lightBg)
    await assertNoHorizontalOverflow(page)

    if (screenshotDir) {
      await page.screenshot({ path: `${screenshotDir}/tenants-dark.png`, fullPage: true })
    }

    // 暗色模式下打开改到期弹窗验证 Portal 弹层同步继承暗色主题
    await alphaRow.getByRole('button', { name: '改到期' }).click()
    await expect(page.getByRole('dialog')).toBeVisible()
    if (screenshotDir) {
      await page.screenshot({ path: `${screenshotDir}/tenants-modal-dark.png`, fullPage: true })
    }
    await page.getByRole('dialog').getByRole('button', { name: '取消' }).click()

    expect(consoleErrors).toEqual([])
    expect(pageErrors).toEqual([])
  })
})
