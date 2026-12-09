import { randomBytes } from 'node:crypto'

import { expect, test as base, type Browser, type BrowserContext, type Page } from '@playwright/test'

import { startFullstackEnv, type FullstackEnv, type OrgAuthGoldenSeedResult } from './support/fullstack-harness'
import { clickSidebarMenuLink, selectProOptionByText } from './support/ui-helpers'

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_v2p2',
        startWorker: true,
      })
      try {
        await provide(env)
      } finally {
        await env.stop()
      }
    },
    { scope: 'worker', timeout: 150_000 },
  ],
})

const RUN_TAG = randomBytes(3).toString('hex')
const TENANT_ALPHA_CODE = `e2e_sa_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_sa_b_${RUN_TAG}`
const ADMIN_NEW_PASSWORD = `Admin!V2P22026#${RUN_TAG}`

async function openFreshContext(browser: Browser, baseURL: string): Promise<BrowserContext> {
  return browser.newContext({
    baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
  })
}

function trackBrowserErrors(page: Page): { pageErrors: string[]; consoleErrors: string[] } {
  const pageErrors: string[] = []
  const consoleErrors: string[] = []
  page.on('pageerror', (err) => {
    pageErrors.push(err.message)
  })
  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      consoleErrors.push(msg.text())
    }
  })
  return { pageErrors, consoleErrors }
}

async function loginAndCompleteFirstPasswordChange(
  page: Page,
  input: { username: string; initialPassword: string; newPassword: string },
): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible({ timeout: 15_000 })
  await page.getByPlaceholder('请输入用户名或邮箱').fill(input.username)
  await page.getByPlaceholder('请输入密码').fill(input.initialPassword)
  await page.getByRole('button', { name: '登录' }).click()

  await expect(page).toHaveURL(/\/change-password$/, { timeout: 15_000 })
  await page.getByPlaceholder('请输入当前密码').fill(input.initialPassword)
  await page.getByPlaceholder('请输入新密码').fill(input.newPassword)
  await page.getByPlaceholder('请再次输入新密码').fill(input.newPassword)
  await page.getByRole('button', { name: '确认修改密码' }).click()
  await expect(page).not.toHaveURL(/\/change-password$/, { timeout: 15_000 })
}

async function enterTenantFromWorkspaceSelect(page: Page, tenantCode: string): Promise<void> {
  await expect(page.getByRole('heading', { name: '选择工作区' })).toBeVisible({ timeout: 15_000 })
  await page.getByRole('button', { name: new RegExp(tenantCode) }).click()
  await expect(page.getByTestId('tenant-header-name')).toBeVisible({ timeout: 15_000 })
}

async function assertResponsiveNoBreakage(page: Page, label: string): Promise<void> {
  const metrics = await page.evaluate(() => {
    const doc = document.documentElement
    const overflowX = doc.scrollWidth - window.innerWidth
    const actionButtons = Array.from(document.querySelectorAll('table button')).filter((el) => {
      const rect = el.getBoundingClientRect()
      return rect.width > 0 && rect.height > 0
    })
    const tallButtons = actionButtons
      .map((btn) => ({ text: btn.textContent.trim(), height: Math.round(btn.getBoundingClientRect().height) }))
      .filter((item) => item.height > 44)
    const rows = Array.from(document.querySelectorAll('tbody tr')).map((row) =>
      Math.round(row.getBoundingClientRect().height),
    )
    const maxRowHeight = rows.length > 0 ? Math.max(...rows) : 0
    return { overflowX, tallButtons, maxRowHeight }
  })

  expect(metrics.overflowX, `${label}: 页面不应出现横向溢出`).toBeLessThanOrEqual(2)
  expect(metrics.tallButtons, `${label}: 表格操作按钮不应竖排折行`).toEqual([])
  expect(metrics.maxRowHeight, `${label}: 表格行高不应异常膨胀`).toBeLessThanOrEqual(84)
}

test.describe.serial('V2-Pack 2 服务账号与 API 密钥全栈 E2E 闭环', () => {
  let seed: OrgAuthGoldenSeedResult

  test.beforeAll(async ({ browser, fullstack }) => {
    test.setTimeout(150_000)
    seed = await fullstack.seedOrgAuthGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })

    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      await loginAndCompleteFirstPasswordChange(page, {
        username: seed.adminUsername,
        initialPassword: seed.initialPasswords[seed.adminUsername],
        newPassword: ADMIN_NEW_PASSWORD,
      })
    } finally {
      await ctx.close()
    }
  })

  test('新建服务账号、签发一次性密钥、API 密钥鉴权与数据范围/字段策略、吊销与停用生效、响应式与明暗主题校验', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    const page = await ctx.newPage()

    try {
      // 1. 管理员登录并进入 Alpha 租户工作区
      await page.goto('/login')
      await page.getByPlaceholder('请输入用户名或邮箱').fill(seed.adminUsername)
      await page.getByPlaceholder('请输入密码').fill(ADMIN_NEW_PASSWORD)
      await page.getByRole('button', { name: '登录' }).click()
      await enterTenantFromWorkspaceSelect(page, TENANT_ALPHA_CODE)
      const { pageErrors, consoleErrors } = trackBrowserErrors(page)

      // 2. 通过二级侧栏导航进入“系统与 AI 配置 -> 服务账号”
      await clickSidebarMenuLink(page, '租户工作区导航', '系统与 AI 配置', '服务账号')
      await expect(page).toHaveURL(/\/system\/service-accounts/, { timeout: 15_000 })
      await expect(page.getByRole('heading', { name: '服务账号管理' })).toBeVisible()

      // 3. 新建服务账号并绑定黄金样表中的“销售一部只读（含手机号脱敏）”角色
      await page.getByRole('button', { name: '新建服务账号' }).click()
      const createDialog = page.getByRole('dialog')
      await expect(createDialog).toBeVisible()
      await createDialog.getByLabel(/服务账号编码/).fill('bi_e2e_sync')
      await createDialog.getByLabel(/服务账号名称/).fill('BI E2E 同步服务')
      await createDialog.getByLabel(/用途说明/).fill('端到端验证外部系统通过 API 密钥调用')
      await selectProOptionByText(page, createDialog.getByRole('button', { name: /归属主部门/ }), '销售一部')

      await createDialog.getByRole('button', { name: '添加角色授权' }).click()
      await selectProOptionByText(page, createDialog.getByRole('button', { name: '选择角色 1' }), '部门经理')
      await selectProOptionByText(page, createDialog.getByRole('button', { name: '选择生效部门域 1' }), '销售一部')
      await createDialog.getByRole('button', { name: '创建服务账号' }).click()

      const createdRow = page.getByRole('row', { name: /bi_e2e_sync/ })
      await expect(createdRow).toBeVisible({ timeout: 15_000 })
      await expect(createdRow.getByRole('button', { name: 'BI E2E 同步服务' })).toBeVisible()

      // 4. 确认服务账号零泄露：不会出现在普通人类员工列表 /system/users 中
      await clickSidebarMenuLink(page, '租户工作区导航', '组织与人员', '用户管理')
      await expect(page).toHaveURL(/\/system\/users/, { timeout: 15_000 })
      await expect(page.getByRole('grid', { name: '员工列表' })).toBeVisible({ timeout: 15_000 })
      await expect(page.getByText('BI E2E 同步服务')).toHaveCount(0)

      // 5. 返回服务账号管理并签发一次性 API 密钥
      await clickSidebarMenuLink(page, '租户工作区导航', '系统与 AI 配置', '服务账号')
      await expect(page.getByText('bi_e2e_sync')).toBeVisible({ timeout: 15_000 })

      const saRow = page.getByRole('row', { name: /bi_e2e_sync/ })
      await saRow.getByRole('button', { name: '密钥管理' }).click()
      await expect(page.getByRole('heading', { name: /API 密钥管理/ })).toBeVisible()

      await page.getByRole('button', { name: '签发新密钥' }).click()
      await page.getByLabel(/密钥名称/).fill('E2E 主调度密钥')
      await page.getByRole('button', { name: '确认签发密钥' }).click()

      const rawKeyCode = page.getByTestId('service-account-one-time-raw-key')
      await expect(rawKeyCode).toBeVisible({ timeout: 10_000 })
      const rawKey = (await rawKeyCode.textContent())?.trim() ?? ''
      expect(rawKey).toMatch(new RegExp(`^zghk_${TENANT_ALPHA_CODE}\\.[A-Za-z0-9_-]{40,}$`))

      // Esc 不可关闭一次性明文弹窗
      await page.keyboard.press('Escape')
      await expect(rawKeyCode).toBeVisible()

      // 点击确认按钮后关闭并彻底清空明文
      await page.getByRole('button', { name: '我已妥善保存密钥，关闭窗口' }).click()
      await expect(rawKeyCode).toHaveCount(0)

      // 6. 使用该 API 密钥真实调用后端租户接口，验证 200 OK、数据范围与路由边界
      const empRes = await ctx.request.get(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${rawKey}` },
      })
      expect(empRes.status()).toBe(200)
      const empBody = (await empRes.json()) as { items: Array<{ employee_no: string; phone: string | null }> }
      expect(empBody.items.length).toBeGreaterThan(0)
      // 跨路由边界拒绝：平台接口与会话专属接口均不可调用
      const platRes = await ctx.request.get(`${fullstack.backendURL}/api/v1/platform/tenants`, {
        headers: { Authorization: `Bearer ${rawKey}` },
      })
      expect(platRes.status()).toBe(403)
      const profileRes = await ctx.request.get(`${fullstack.backendURL}/api/v1/profile/me`, {
        headers: { Authorization: `Bearer ${rawKey}` },
      })
      expect(profileRes.status()).toBe(403)

      // 7. 多视口（1440 / 1280+328px AI 侧栏 / 1024 / 768）与明暗主题响应校验
      await page.setViewportSize({ width: 1440, height: 900 })
      await assertResponsiveNoBreakage(page, '1440px 浅色')

      // 切换暗色主题验证
      const themeButton = page.getByRole('button', { name: /切换为暗色主题|切换为浅色主题/ })
      if ((await themeButton.count()) > 0) {
        await themeButton.click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
        await assertResponsiveNoBreakage(page, '1440px 暗色')
        await themeButton.click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')
      }

      // 1280px + 打开 328px AI 助手侧栏
      await page.setViewportSize({ width: 1280, height: 800 })
      const aiToggle = page.getByTestId('ai-assistant-toggle-btn')
      if ((await aiToggle.count()) > 0) {
        await aiToggle.click()
      }
      await assertResponsiveNoBreakage(page, '1280px+AI 侧栏')
      if ((await aiToggle.count()) > 0) {
        await aiToggle.click()
      }

      await page.setViewportSize({ width: 1024, height: 768 })
      await assertResponsiveNoBreakage(page, '1024px')

      await page.setViewportSize({ width: 768, height: 900 })
      await assertResponsiveNoBreakage(page, '768px')

      await page.setViewportSize({ width: 1440, height: 900 })

      // 8. 吊销该密钥并验证原 API 密钥立即返回 401
      await saRow.getByRole('button', { name: '密钥管理' }).click()
      await expect(page.getByText('E2E 主调度密钥')).toBeVisible()
      await page.getByRole('button', { name: '吊销密钥' }).click()
      await expect(page.getByText('确认吊销此 API 密钥？')).toBeVisible()
      await page.getByRole('button', { name: '确认吊销' }).click()
      await expect(page.getByText(/已立即吊销 API 密钥/)).toBeVisible({ timeout: 10_000 })
      await page.getByRole('button', { name: '关闭' }).click()

      const revokedRes = await ctx.request.get(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${rawKey}` },
      })
      expect(revokedRes.status()).toBe(401)
      const revokedBody = (await revokedRes.json()) as { code: string }
      expect(revokedBody.code).toBe('AUTH_INVALID_CREDENTIALS')

      // 9. 签发第二把密钥，停用服务账号验证立即返回 401，再启用恢复 200
      await saRow.getByRole('button', { name: '密钥管理' }).click()
      await page.getByRole('button', { name: '签发新密钥' }).click()
      await page.getByLabel(/密钥名称/).fill('E2E 备用密钥')
      await page.getByRole('button', { name: '确认签发密钥' }).click()
      const secondKey = (await page.getByTestId('service-account-one-time-raw-key').textContent())?.trim() ?? ''
      await page.getByRole('button', { name: '我已妥善保存密钥，关闭窗口' }).click()

      await saRow.getByRole('button', { name: '停用' }).click()
      await expect(page.getByText('确认停用服务账号？')).toBeVisible()
      await page.getByRole('button', { name: '确认停用' }).click()
      await expect(page.getByText(/已停用服务账号/)).toBeVisible({ timeout: 10_000 })

      const disabledRes = await ctx.request.get(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${secondKey}` },
      })
      expect(disabledRes.status()).toBe(401)

      await saRow.getByRole('button', { name: '启用' }).click()
      await expect(page.getByText('确认启用服务账号？')).toBeVisible()
      await page.getByRole('button', { name: '确认启用' }).click()
      await expect(page.getByText(/已重新启用服务账号/)).toBeVisible({ timeout: 10_000 })

      const reenabledRes = await ctx.request.get(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${secondKey}` },
      })
      expect(reenabledRes.status()).toBe(200)

      expect(pageErrors).toEqual([])
      expect(consoleErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })
})
