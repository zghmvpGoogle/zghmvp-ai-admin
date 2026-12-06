import { randomBytes } from 'node:crypto'
import { mkdirSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { expect, test as base, type Browser, type BrowserContext, type Page } from '@playwright/test'

import {
  isProcessGroupAlive,
  startFullstackEnv,
  type FullstackEnv,
  type Slice3aGoldenSeedResult,
} from './support/fullstack-harness'

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_s4',
        startWorker: true,
        startSecondaryBackend: true,
      })
      try {
        await provide(env)
      } finally {
        await env.stop()
      }
    },
    { scope: 'worker', timeout: 180_000 },
  ],
})

const RUN_TAG = randomBytes(3).toString('hex')
const TENANT_ALPHA_CODE = `e2e_s4_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_s4_b_${RUN_TAG}`
const SCREENSHOTS_DIR = resolve(process.cwd(), 'e2e-diagnostics', 's4-screenshots')

const PASSWORDS = {
  adminInitialChanged: `AdminS4!2026#${RUN_TAG}`,
  adminRotated: `AdminS4New!2026#${RUN_TAG}`,
  wangFang: `WangFangS4!2026#${RUN_TAG}`,
  zhaoLei: `ZhaoLeiS4!2026#${RUN_TAG}`,
} as const

// 仅使用 RFC 2606 保留不可解析域名，绝不产生外部网络请求
const TEST_SECRET_TOKEN = `abcdef0123456789${RUN_TAG}`
const TEST_MONITORING_DSN = `https://${TEST_SECRET_TOKEN}@glitchtip.invalid/1`

function trackConsoleAndPageErrors(page: Page): { pageErrors: string[]; consoleErrors: string[] } {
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

async function openFreshContext(browser: Browser, baseURL: string): Promise<BrowserContext> {
  return browser.newContext({
    baseURL,
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
  })
}

async function loginAndCompleteFirstPasswordChange(
  page: Page,
  input: { username: string; initialPassword: string; newPassword: string },
): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
  await page.getByPlaceholder('请输入用户名或邮箱').fill(input.username)
  await page.getByPlaceholder('请输入密码').fill(input.initialPassword)
  await page.getByRole('button', { name: '登录' }).click()

  await expect(page).toHaveURL(/\/change-password$/)
  await page.getByPlaceholder('请输入当前密码').fill(input.initialPassword)
  await page.getByPlaceholder('请输入新密码').fill(input.newPassword)
  await page.getByPlaceholder('请再次输入新密码').fill(input.newPassword)
  await page.getByRole('button', { name: '确认修改密码' }).click()
}

async function loginWithPassword(page: Page, username: string, password: string): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
  await page.getByPlaceholder('请输入用户名或邮箱').fill(username)
  await page.getByPlaceholder('请输入密码').fill(password)
  await page.getByRole('button', { name: '登录' }).click()
}

async function enterPlatformFromSelectTenant(page: Page): Promise<void> {
  await expect(page).toHaveURL(/\/select-tenant$/)
  await page.getByRole('button', { name: /进入平台管理/ }).click()
  await expect(page).toHaveURL(/\/platform\//)
}

async function enterTenantFromSelectTenant(page: Page, tenantName: string): Promise<void> {
  await expect(page).toHaveURL(/\/select-tenant$/)
  await page
    .getByRole('region', { name: '我的租户工作区' })
    .getByRole('button', { name: new RegExp(tenantName) })
    .click()
  await expect(page).toHaveURL(/\/system\//)
}

test.describe.serial('配置与个人中心切片 S4 双实例全栈终验（真实 uvicorn ×2 + worker + PostgreSQL 18）', () => {
  test.describe.configure({ timeout: 90_000 })
  let seed!: Slice3aGoldenSeedResult
  let currentAdminPassword: string = PASSWORDS.adminInitialChanged

  test.beforeAll(async ({ fullstack }) => {
    expect(fullstack.workerPid).not.toBeNull()
    expect(isProcessGroupAlive(fullstack.workerPid)).toBe(true)
    expect(fullstack.secondaryBackendPid).not.toBeNull()
    expect(fullstack.secondaryBackendPid).not.toBe(fullstack.backendPid)
    expect(isProcessGroupAlive(fullstack.secondaryBackendPid)).toBe(true)
    expect(fullstack.secondaryBackendURL).not.toBeNull()
    expect(fullstack.secondaryBackendURL).not.toBe(fullstack.backendURL)
    expect(fullstack.secondaryBaseURL).not.toBeNull()
    expect(fullstack.secondaryBaseURL).not.toBe(fullstack.baseURL)

    seed = await fullstack.seedSlice3aGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })
  })

  test('场景 1（A1/A2/A3）：租户调松阈值被拒、调严保存生效、平台随后调得更严后租户覆盖自动失效', async ({
    browser,
    fullstack,
  }) => {
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await adminCtx.newPage()
      const { pageErrors } = trackConsoleAndPageErrors(page)
      let latestTenantToken = ''
      page.on('response', async (resp) => {
        if (resp.url().endsWith('/api/v1/session/tenant') || resp.url().endsWith('/api/v1/session/refresh')) {
          try {
            const data = (await resp.json()) as { access_token?: string }
            if (typeof data.access_token === 'string') {
              latestTenantToken = data.access_token
            }
          } catch {
            // 忽略非 JSON
          }
        }
      })

      const adminInitPwd = seed.initialPasswords[seed.adminUsername]
      if (!adminInitPwd) {
        throw new Error('缺少种子平台管理员初始密码')
      }
      await loginAndCompleteFirstPasswordChange(page, {
        username: seed.adminUsername,
        initialPassword: adminInitPwd,
        newPassword: PASSWORDS.adminInitialChanged,
      })
      await enterTenantFromSelectTenant(page, seed.alphaName)

      // 进入租户系统参数页
      await page.getByRole('navigation', { name: '租户工作区导航' }).getByRole('link', { name: '系统参数' }).click()
      await expect(page).toHaveURL(/\/system\/settings$/)
      await expect(page.getByRole('heading', { name: '系统参数' })).toBeVisible()

      // 1) 把“会话空闲超时”调得比平台值（默认 28800）更松 -> 前端拦截提示“仅可调严”，保存不生效
      const idleRow = page.getByTestId('setting-item-session.idle_timeout_seconds')
      const idleInput = idleRow.getByLabel('会话空闲超时')
      await idleInput.fill('36000')
      await page.getByTestId('settings-save-bar').getByRole('button', { name: '保存' }).click()
      await expect(page.getByTestId('setting-error-session.idle_timeout_seconds')).toContainText('仅可调严')

      // 同步直连后端验证绕过前端表单直接提交更松值同样被后端 422 config_not_stricter 拒绝
      expect(latestTenantToken).not.toBe('')
      const looserResp = await fetch(`${fullstack.backendURL}/api/v1/tenant/settings`, {
        method: 'PUT',
        headers: {
          Authorization: `Bearer ${latestTenantToken}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          expected_version: 1,
          changes: [{ key: 'session.idle_timeout_seconds', action: 'set', value: 36000 }],
        }),
      })
      expect(looserResp.status).toBe(422)
      const looserJson = (await looserResp.json()) as {
        code?: string
        detail?: { fields?: Array<{ code?: string }> }
      }
      expect(looserJson.code).toBe('VALIDATION_FAILED')
      expect(looserJson.detail?.fields?.[0]?.code).toBe('config_not_stricter')

      // 2) 调严为 14400 -> 保存成功，显示“已覆盖”与生效值 14,400 秒
      await idleInput.fill('14400')
      await page.getByTestId('settings-save-bar').getByRole('button', { name: '保存' }).click()
      await expect(page.getByTestId('settings-form-success')).toBeVisible()
      await expect(idleRow).toContainText('已覆盖')
      await expect(idleRow).toContainText('14,400 秒')

      // 3) 切换至平台管理工作区，把平台“会话空闲超时”调得比租户覆盖更严（7200 秒）
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: /平台管理/ }).click()
      await expect(page).toHaveURL(/\/platform\//)

      await page.getByRole('navigation', { name: '平台管理导航' }).getByRole('link', { name: '系统参数' }).click()
      await expect(page).toHaveURL(/\/platform\/settings$/)
      const platIdleRow = page.getByTestId('setting-item-session.idle_timeout_seconds')
      await platIdleRow.getByLabel('会话空闲超时').fill('7200')
      await page.getByTestId('settings-save-bar').getByRole('button', { name: '保存' }).click()
      await expect(page.getByTestId('settings-form-success')).toBeVisible()

      // 4) 切回租户工作区 /system/settings -> 原 14400 覆盖标记“覆盖已失效”，生效值 = 平台值 7,200 秒
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.alphaName) }).click()
      await expect(page).toHaveURL(/\/system\//)
      await page.getByRole('navigation', { name: '租户工作区导航' }).getByRole('link', { name: '系统参数' }).click()
      await expect(page).toHaveURL(/\/system\/settings$/)

      const updatedIdleRow = page.getByTestId('setting-item-session.idle_timeout_seconds')
      await expect(updatedIdleRow).toContainText('覆盖已失效')
      await expect(updatedIdleRow).toContainText('7,200 秒')

      // 清理还原平台默认会话空闲超时（恢复默认），不污染后续用例
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: /平台管理/ }).click()
      await page.getByRole('navigation', { name: '平台管理导航' }).getByRole('link', { name: '系统参数' }).click()
      await page
        .getByTestId('setting-item-session.idle_timeout_seconds')
        .getByRole('button', { name: '恢复默认' })
        .click()
      await page.getByTestId('settings-save-bar').getByRole('button', { name: '保存' }).click()
      await expect(page.getByTestId('settings-form-success')).toBeVisible()

      expect(pageErrors).toEqual([])
    } finally {
      await adminCtx.close()
    }
  })

  test('场景 2（A5/B1/G2）：双实例跨进程实时刷新与全局水印生效、不拦截点击，且实例 B 的 getCurrentSession 与 A 一致', async ({
    browser,
    fullstack,
  }) => {
    const secondaryBaseURL = fullstack.secondaryBaseURL
    const secondaryBackendURL = fullstack.secondaryBackendURL
    if (!secondaryBaseURL || !secondaryBackendURL) {
      throw new Error('双实例 E2E 缺少第二实例地址')
    }
    expect(new URL(secondaryBaseURL).port).not.toBe(new URL(fullstack.baseURL).port)
    expect(new URL(secondaryBackendURL).port).not.toBe(new URL(fullstack.backendURL).port)

    const ctxA = await openFreshContext(browser, fullstack.baseURL)
    const ctxB = await openFreshContext(browser, secondaryBaseURL)
    try {
      const pageA = await ctxA.newPage()
      const pageB = await ctxB.newPage()
      const errorsA = trackConsoleAndPageErrors(pageA)
      const errorsB = trackConsoleAndPageErrors(pageB)

      // 1) 租户用户王芳经实例 B 登录并进入 alpha 工作区：默认开启水印，文本含姓名/账号与当前时间
      const wfInitPwd = seed.initialPasswords.wang_fang
      if (!wfInitPwd) {
        throw new Error('缺少王芳初始密码')
      }
      let latestInstanceBToken = ''
      pageB.on('response', async (resp) => {
        if (
          resp.url().endsWith('/api/v1/session/login') ||
          resp.url().endsWith('/api/v1/session/password') ||
          resp.url().endsWith('/api/v1/session/tenant') ||
          resp.url().endsWith('/api/v1/session/refresh')
        ) {
          try {
            const data = (await resp.json()) as { access_token?: string }
            if (typeof data.access_token === 'string') {
              latestInstanceBToken = data.access_token
            }
          } catch {
            // 忽略非 JSON
          }
        }
      })

      await loginAndCompleteFirstPasswordChange(pageB, {
        username: 'wang_fang',
        initialPassword: wfInitPwd,
        newPassword: PASSWORDS.wangFang,
      })
      await expect(pageB).toHaveURL(/\/system\/users/)

      // 确认浏览器 B 的页面确实挂在实例 B 端口
      expect(new URL(pageB.url()).port).toBe(new URL(secondaryBaseURL).port)

      const watermarkB = pageB.getByTestId('page-watermark')
      await expect(watermarkB).toBeVisible()
      await expect(watermarkB).toHaveAttribute('aria-hidden', 'true')
      const initialWmText = (await watermarkB.getAttribute('data-watermark-text')) ?? ''
      expect(initialWmText).toContain('王芳')
      expect(initialWmText).toMatch(/\d{4}-\d{2}-\d{2} \d{2}:\d{2}/)

      // 验证水印 pointer-events: none 且不拦截下方按钮点击
      const pointerEvents = await watermarkB.evaluate((el) => window.getComputedStyle(el).pointerEvents)
      expect(pointerEvents).toBe('none')

      // 2) 平台管理员在实例 A 关闭平台水印
      await loginWithPassword(pageA, seed.adminUsername, currentAdminPassword)
      await enterPlatformFromSelectTenant(pageA)
      await pageA.getByRole('navigation', { name: '平台管理导航' }).getByRole('link', { name: '系统参数' }).click()
      await expect(pageA).toHaveURL(/\/platform\/settings$/)

      const platWmRow = pageA.getByTestId('setting-item-watermark.enabled')
      await platWmRow.getByTestId('setting-switch-watermark.enabled').click()
      await pageA.getByTestId('settings-save-bar').getByRole('button', { name: '保存' }).click()
      await expect(pageA.getByTestId('settings-form-success')).toBeVisible()
      await expect(pageA.getByTestId('page-watermark')).toHaveCount(0)

      // 3) 浏览器 B（连实例 B）触发窗口聚焦刷新 -> 实例 B 收到 LISTEN/NOTIFY 后水印消失
      await pageB.evaluate(() => {
        window.dispatchEvent(new Event('focus'))
      })
      await expect(pageB.getByTestId('page-watermark')).toHaveCount(0, { timeout: 15_000 })

      // 直接用王芳当前有效令牌直连实例 B 的 /api/v1/session/me（不经实例 A）验证双实例快照一致
      expect(latestInstanceBToken).not.toBe('')
      const meRespOff = await fetch(`${secondaryBackendURL}/api/v1/session/me`, {
        headers: { Authorization: `Bearer ${latestInstanceBToken}` },
      })
      expect(meRespOff.status).toBe(200)
      const meJsonOff = (await meRespOff.json()) as { display?: { watermark?: { enabled: boolean; text: string } } }
      expect(meJsonOff.display?.watermark?.enabled).toBe(false)

      // 4) 租户管理员在实例 A 开启本租户 alpha 水印覆盖（平台关闭时允许租户调严开启）
      await pageA.getByTestId('workspace-switcher-trigger').click()
      await pageA.getByRole('button', { name: new RegExp(seed.alphaName) }).click()
      await pageA.getByRole('navigation', { name: '租户工作区导航' }).getByRole('link', { name: '系统参数' }).click()
      await expect(pageA).toHaveURL(/\/system\/settings$/)

      await pageA.getByTestId('setting-switch-watermark.enabled').click()
      await pageA.getByTestId('settings-save-bar').getByRole('button', { name: '保存' }).click()
      await expect(pageA.getByTestId('settings-form-success')).toBeVisible()

      // 5) 浏览器 B（连实例 B）重新聚焦 -> 水印出现且下方按钮可正常点击
      await pageB.evaluate(() => {
        window.dispatchEvent(new Event('focus'))
      })
      await expect(pageB.getByTestId('page-watermark')).toBeVisible({ timeout: 15_000 })
      const restoredText = (await pageB.getByTestId('page-watermark').getAttribute('data-watermark-text')) ?? ''
      expect(restoredText).toContain('王芳')
      expect(restoredText).toMatch(/\d{4}-\d{2}-\d{2} \d{2}:\d{2}/)

      // 点击水印下方按钮（主题切换）验证无拦截
      await pageB.getByRole('button', { name: '切换至暗色模式' }).click()
      await expect(pageB.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
      await pageB.getByRole('button', { name: '切换至亮色模式' }).click()
      await expect(pageB.locator('html')).toHaveAttribute('data-theme', 'brand-light')

      // 直连实例 B 验证 display.watermark.enabled === true
      const meRespOn = await fetch(`${secondaryBackendURL}/api/v1/session/me`, {
        headers: { Authorization: `Bearer ${latestInstanceBToken}` },
      })
      expect(meRespOn.status).toBe(200)
      const meJsonOn = (await meRespOn.json()) as { display?: { watermark?: { enabled: boolean; text: string } } }
      expect(meJsonOn.display?.watermark?.enabled).toBe(true)
      expect(meJsonOn.display?.watermark?.text).toContain('王芳')

      // 退出王芳在实例 B 的会话，避免遗留到场景 4 的设备计数
      await pageB.getByRole('button', { name: '退出登录' }).click()
      await expect(pageB).toHaveURL(/\/login$/)

      expect(errorsA.pageErrors).toEqual([])
      expect(errorsB.pageErrors).toEqual([])
    } finally {
      await ctxA.close()
      await ctxB.close()
    }
  })

  test('场景 3（E1）：在个人中心修改密码后当前上下文保持在线并提示，另一工作区上下文立即失效返回登录页，新密码可正常登录', async ({
    browser,
    fullstack,
  }) => {
    const ctx1 = await openFreshContext(browser, fullstack.baseURL)
    const ctx2 = await openFreshContext(browser, fullstack.baseURL)
    const ctx3 = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page1 = await ctx1.newPage()
      const page2 = await ctx2.newPage()
      const page3 = await ctx3.newPage()
      const errors1 = trackConsoleAndPageErrors(page1)

      // 上下文 1 进入平台管理，上下文 2 进入租户 alpha
      await loginWithPassword(page1, seed.adminUsername, currentAdminPassword)
      await enterPlatformFromSelectTenant(page1)

      await loginWithPassword(page2, seed.adminUsername, currentAdminPassword)
      await enterTenantFromSelectTenant(page2, seed.alphaName)

      // 上下文 1 从顶栏头像下拉菜单进入“个人中心”
      await page1.getByTestId('platform-current-account').click()
      await page1.getByRole('menuitem', { name: '个人中心' }).click()
      await expect(page1).toHaveURL(/\/platform\/profile$/)
      await expect(page1.getByTestId('profile-account-card')).toBeVisible()
      await expect(page1.getByTestId('profile-employee-card')).toHaveCount(0)

      // 修改密码
      await page1.getByRole('button', { name: '修改密码' }).click()
      const modal = page1.getByRole('dialog')
      await modal.getByPlaceholder('请输入当前密码').fill(currentAdminPassword)
      await modal.getByPlaceholder('请输入新密码').fill(PASSWORDS.adminRotated)
      await modal.getByPlaceholder('请再次输入新密码').fill(PASSWORDS.adminRotated)
      await modal.getByRole('button', { name: '确认修改密码' }).click()

      // 上下文 1 不掉线且显示成功提示
      await expect(page1.getByTestId('profile-feedback')).toContainText('已退出其他设备上的登录')
      await expect(page1).toHaveURL(/\/platform\/profile$/)
      currentAdminPassword = PASSWORDS.adminRotated

      // 上下文 2（租户工作会话）下一次请求/刷新立即回到登录页
      await page2.reload()
      await expect(page2).toHaveURL(/\/login$/, { timeout: 15_000 })

      // 上下文 3 用新密码正常登录
      await loginWithPassword(page3, seed.adminUsername, currentAdminPassword)
      await enterPlatformFromSelectTenant(page3)
      await expect(page3).toHaveURL(/\/platform\//)

      expect(errors1.pageErrors).toEqual([])
    } finally {
      await ctx1.close()
      await ctx2.close()
      await ctx3.close()
    }
  })

  test('场景 4（E2）：登录设备列表展示当前设备（无下线）、下线单个设备与下线其他全部设备均使对应上下文回到登录页', async ({
    browser,
    fullstack,
  }) => {
    const ctx1 = await openFreshContext(browser, fullstack.baseURL)
    const ctx2 = await openFreshContext(browser, fullstack.baseURL)
    const ctx3 = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page1 = await ctx1.newPage()
      const page2 = await ctx2.newPage()
      const page3 = await ctx3.newPage()
      const errors1 = trackConsoleAndPageErrors(page1)

      await loginWithPassword(page1, 'wang_fang', PASSWORDS.wangFang)
      await expect(page1).toHaveURL(/\/system\/users/)

      await loginWithPassword(page2, 'wang_fang', PASSWORDS.wangFang)
      await expect(page2).toHaveURL(/\/system\/users/)

      await loginWithPassword(page3, 'wang_fang', PASSWORDS.wangFang)
      await expect(page3).toHaveURL(/\/system\/users/)

      // 上下文 1 通过顶栏头像菜单进入租户个人中心 /profile
      await page1.getByTestId('tenant-current-employee').click()
      await page1.getByRole('menuitem', { name: '个人中心' }).click()
      await expect(page1).toHaveURL(/\/profile$/)

      // 租户工作区展示只读员工资料卡片
      await expect(page1.getByTestId('profile-employee-card')).toBeVisible()
      await expect(page1.getByTestId('profile-employee-card')).toContainText('由租户管理员维护')

      // 登录设备列表有 3 行，其中 1 行“当前设备”无下线按钮，其余 2 行有“下线”
      const sessionsGrid = page1.getByRole('grid', { name: '登录设备列表' })
      await expect(sessionsGrid.getByText('当前设备')).toBeVisible()
      const revokeButtons = sessionsGrid.getByRole('button', { name: '下线' })
      await expect(revokeButtons).toHaveCount(2)

      // 下线其中 1 个设备
      await revokeButtons.first().click()
      await expect(page1.getByTestId('profile-feedback')).toContainText('已下线该登录设备')
      await expect(sessionsGrid.getByRole('button', { name: '下线' })).toHaveCount(1)

      // 点击“下线其他全部设备”并确认
      await page1.getByRole('button', { name: '下线其他全部设备' }).click()
      const confirmDialog = page1.getByRole('alertdialog')
      await confirmDialog.getByRole('button', { name: '确认下线全部' }).click()
      await expect(page1.getByTestId('profile-feedback')).toContainText('已下线其他')
      await expect(sessionsGrid.getByRole('button', { name: '下线' })).toHaveCount(0)

      // 上下文 2 与上下文 3 均在下次刷新时被带回登录页，上下文 1 仍保持在线
      await page2.reload()
      await expect(page2).toHaveURL(/\/login$/, { timeout: 15_000 })
      await page3.reload()
      await expect(page3).toHaveURL(/\/login$/, { timeout: 15_000 })
      await page1.reload()
      await expect(page1).toHaveURL(/\/profile$/)

      expect(errors1.pageErrors).toEqual([])
    } finally {
      await ctx1.close()
      await ctx2.close()
      await ctx3.close()
    }
  })

  test('场景 5（F1–F4）：数据字典增删改、唯一冲突、停用启用、拖拽排序刷新保持、非空删除保护与内置只读', async ({
    browser,
    fullstack,
  }) => {
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      const { pageErrors } = trackConsoleAndPageErrors(page)

      await loginWithPassword(page, seed.adminUsername, currentAdminPassword)
      await enterTenantFromSelectTenant(page, seed.alphaName)

      await page.getByRole('navigation', { name: '租户工作区导航' }).getByRole('link', { name: '数据字典' }).click()
      await expect(page).toHaveURL(/\/system\/dictionaries/)

      // 1) 内置“成员状态”“提醒级别”完全只读，详情区与字典项区无任何写按钮
      const typeGrid = page.getByRole('grid', { name: '字典类型列表' })
      for (const builtinName of ['成员状态', '提醒级别']) {
        await typeGrid.getByText(builtinName).click()
        const detailHeader = page.getByTestId('dictionary-type-detail-header')
        await expect(detailHeader).toContainText(builtinName)
        await expect(page.getByTestId('dictionary-builtin-notice')).toBeVisible()
        await expect(detailHeader.getByRole('button', { name: '编辑类型' })).toHaveCount(0)
        await expect(detailHeader.getByRole('button', { name: '删除类型' })).toHaveCount(0)
        const itemsCard = page.getByTestId('dictionary-items-card')
        await expect(itemsCard.getByRole('button', { name: '新增字典项' })).toHaveCount(0)
        await expect(itemsCard.getByRole('button', { name: '编辑' })).toHaveCount(0)
        await expect(itemsCard.getByRole('button', { name: '删除' })).toHaveCount(0)
      }

      // 2) 新建自定义类型
      const customCode = `e2e_priority_${RUN_TAG}`
      await page.getByRole('button', { name: '新建类型' }).click()
      const createTypeDrawer = page.getByRole('dialog')
      await createTypeDrawer.getByPlaceholder('如 customer_level').fill(customCode)
      await createTypeDrawer.getByPlaceholder('如 客户等级').fill('工单优先级')
      await createTypeDrawer.getByRole('button', { name: '确认新建' }).click()
      await expect(page.getByTestId('dictionary-type-detail-header')).toContainText(customCode)

      // 唯一冲突提示（重复编码）
      await page.getByRole('button', { name: '新建类型' }).click()
      const dupTypeDrawer = page.getByRole('dialog')
      await dupTypeDrawer.getByPlaceholder('如 customer_level').fill(customCode)
      await dupTypeDrawer.getByPlaceholder('如 客户等级').fill('重复名称')
      await dupTypeDrawer.getByRole('button', { name: '确认新建' }).click()
      await expect(dupTypeDrawer.getByRole('alert')).toContainText('已存在')
      await dupTypeDrawer.getByRole('button', { name: '取消' }).click()

      // 3) 新增 2 个字典项：p1（紧急）、p2（常规）
      await page.getByRole('button', { name: '新增字典项' }).click()
      let itemDrawer = page.getByRole('dialog')
      await itemDrawer.getByPlaceholder('如 vip_gold').fill('p1')
      await itemDrawer.getByPlaceholder('如 金牌客户').fill('紧急')
      await itemDrawer.getByRole('button', { name: '确认新增' }).click()
      await expect(page.getByTestId('dictionary-item-row-p1')).toBeVisible()

      await page.getByRole('button', { name: '新增字典项' }).click()
      itemDrawer = page.getByRole('dialog')
      await itemDrawer.getByPlaceholder('如 vip_gold').fill('p2')
      await itemDrawer.getByPlaceholder('如 金牌客户').fill('常规')
      await itemDrawer.getByRole('button', { name: '确认新增' }).click()
      await expect(page.getByTestId('dictionary-item-row-p2')).toBeVisible()

      // 编辑字典项显示名称
      await page.getByTestId('dictionary-item-row-p2').getByRole('button', { name: '编辑' }).click()
      itemDrawer = page.getByRole('dialog')
      await itemDrawer.getByPlaceholder('如 金牌客户').fill('标准常规')
      await itemDrawer.getByRole('button', { name: '保存修改' }).click()
      await expect(page.getByTestId('dictionary-item-row-p2')).toContainText('标准常规')

      // 停用并重新启用字典项
      await page.getByTestId('dictionary-item-row-p2').getByRole('button', { name: '停用' }).click()
      await expect(page.getByTestId('dictionary-item-row-p2')).toContainText('停用')
      await page.getByTestId('dictionary-item-row-p2').getByRole('button', { name: '启用' }).click()
      await expect(page.getByTestId('dictionary-item-row-p2')).toContainText('启用')

      // 4) 通过 React Aria 拖拽手柄键盘重排 p1 到 p2 之后，刷新页面验证新顺序持久化
      const dragHandleP1 = page.getByTestId('drag-handle-p1')
      await dragHandleP1.focus()
      await page.keyboard.press('Enter')
      await expect(page.locator('[data-drop-target="true"]').first()).toBeVisible()
      await page.keyboard.press('ArrowDown')
      await page.keyboard.press('Enter')
      await expect(page.getByTestId('dictionaries-feedback')).toContainText('字典项顺序已更新')

      // 刷新页面并重新选中该类型，确认顺序 p2 在 p1 前保持不变
      await page.reload()
      await page.getByRole('grid', { name: '字典类型列表' }).getByText('工单优先级').click()
      const itemsCard = page.getByTestId('dictionary-items-card')
      const persistedRows = itemsCard.locator('tbody tr')
      await expect(persistedRows).toHaveCount(2)
      await expect(persistedRows.nth(0)).toHaveAttribute('data-testid', 'dictionary-item-row-p2')
      await expect(persistedRows.nth(1)).toHaveAttribute('data-testid', 'dictionary-item-row-p1')

      // 5) 非空类型删除提示包含字典项数量 2
      await page.getByRole('button', { name: '删除类型' }).click()
      await page.getByRole('alertdialog').getByRole('button', { name: '确认删除' }).click()
      await expect(page.getByTestId('dictionaries-feedback')).toContainText('仍有 2 个字典项')

      // 6) 删除全部字典项后再删除空类型 -> 成功
      for (const val of ['p2', 'p1']) {
        await page.getByTestId(`dictionary-item-row-${val}`).getByRole('button', { name: '删除' }).click()
        await page.getByRole('alertdialog').getByRole('button', { name: '确认删除' }).click()
        await expect(page.getByTestId(`dictionary-item-row-${val}`)).toHaveCount(0)
      }
      await page.getByRole('button', { name: '删除类型' }).click()
      await page.getByRole('alertdialog').getByRole('button', { name: '确认删除' }).click()
      await expect(page.getByTestId('dictionaries-feedback')).toContainText('已删除字典类型')

      expect(pageErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })

  test('场景 6（C1）：敏感配置末四位脱敏回显——网络响应、页面 DOM、平台库密文、审计与应用日志全链路零明文', async ({
    browser,
    fullstack,
  }) => {
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      const { pageErrors } = trackConsoleAndPageErrors(page)
      const settingsResponseBodies: string[] = []

      page.on('response', async (response) => {
        if (response.url().includes('/api/v1/platform/settings')) {
          try {
            settingsResponseBodies.push(await response.text())
          } catch {
            // 忽略
          }
        }
      })

      await loginWithPassword(page, seed.adminUsername, currentAdminPassword)
      await enterPlatformFromSelectTenant(page)
      await page.getByRole('navigation', { name: '平台管理导航' }).getByRole('link', { name: '系统参数' }).click()
      await expect(page).toHaveURL(/\/platform\/settings$/)

      const dsnRow = page.getByTestId('setting-item-monitoring.server_dsn')
      await expect(page.getByTestId('secret-status-monitoring.server_dsn')).toHaveText('未配置')

      // 录入保留域名敏感配置并保存
      await dsnRow.getByRole('button', { name: '更换' }).click()
      await dsnRow.getByLabel('输入新的后端错误监控上报地址').fill(TEST_MONITORING_DSN)
      await page.getByTestId('settings-save-bar').getByRole('button', { name: '保存' }).click()
      await expect(page.getByTestId('settings-form-success')).toBeVisible()

      // 页面仅显示“已配置 ••••id/1”，刷新后仍不回显明文
      await expect(page.getByTestId('secret-status-monitoring.server_dsn')).toHaveText('已配置 ••••id/1')
      expect(await page.content()).not.toContain(TEST_SECRET_TOKEN)

      await page.reload()
      await expect(page.getByTestId('secret-status-monitoring.server_dsn')).toHaveText('已配置 ••••id/1')
      expect(await page.content()).not.toContain(TEST_SECRET_TOKEN)

      // 再次点“更换”确认不回填原值
      await dsnRow.getByRole('button', { name: '更换' }).click()
      await expect(dsnRow.getByLabel('输入新的后端错误监控上报地址')).toHaveValue('')
      await dsnRow.getByRole('button', { name: '取消更换' }).click()

      // 断言全部 /api/v1/platform/settings 响应体零明文
      expect(settingsResponseBodies.length).toBeGreaterThanOrEqual(2)
      for (const body of settingsResponseBodies) {
        expect(body).not.toContain(TEST_SECRET_TOKEN)
        expect(body).not.toContain(TEST_MONITORING_DSN)
      }

      // 直连平台库只读核验密文存储与审计表零明文
      const dbCheck = await fullstack.inspectPlatformSecret({
        key: 'monitoring.server_dsn',
        forbiddenPlaintext: TEST_SECRET_TOKEN,
      })
      expect(dbCheck.exists).toBe(true)
      expect(dbCheck.hasCiphertext).toBe(true)
      expect(dbCheck.hasValueJson).toBe(false)
      expect(dbCheck.ciphertextLen).toBeGreaterThan(20)
      expect(dbCheck.last4).toBe('id/1')
      expect(dbCheck.plaintextInConfigRow).toBe(false)
      expect(dbCheck.auditEventCount).toBeGreaterThanOrEqual(1)
      expect(dbCheck.plaintextInAudit).toBe(false)

      // 核验两个真实后端实例日志文件均不含明文
      expect(readFileSync(fullstack.backendLogPath, 'utf8')).not.toContain(TEST_SECRET_TOKEN)
      if (fullstack.secondaryBackendLogPath) {
        expect(readFileSync(fullstack.secondaryBackendLogPath, 'utf8')).not.toContain(TEST_SECRET_TOKEN)
      }

      // 清除敏感配置并保存 -> 恢复“未配置”
      await dsnRow.getByRole('button', { name: '清除' }).click()
      await page.getByRole('alertdialog').getByRole('button', { name: '确认清除' }).click()
      await page.getByTestId('settings-save-bar').getByRole('button', { name: '保存' }).click()
      await expect(page.getByTestId('settings-form-success')).toBeVisible()
      await expect(page.getByTestId('secret-status-monitoring.server_dsn')).toHaveText('未配置')

      expect(pageErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })

  test('场景 7：无字典/参数权限员工菜单隐藏与直达无权限页 + 个人中心 / 四大 S4 页面亮暗模式截图与零控制台错误', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(90_000)
    mkdirSync(SCREENSHOTS_DIR, { recursive: true })

    // 1) 赵磊（仅 staff，无数据字典与租户系统参数权限）：不显示菜单、直达 URL 显示“无权限访问”，但可正常访问 /profile
    const limitedCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await limitedCtx.newPage()
      const zlInitPwd = seed.initialPasswords.zhao_lei
      if (!zlInitPwd) {
        throw new Error('缺少赵磊初始密码')
      }
      await loginAndCompleteFirstPasswordChange(page, {
        username: 'zhao_lei',
        initialPassword: zlInitPwd,
        newPassword: PASSWORDS.zhaoLei,
      })
      await expect(page).toHaveURL(/\/system\/users/)
      // 登录后再挂接控制台报错监听（避免未登录态 /login 首次探测 /session/refresh 的预期 401 误报）
      const { pageErrors, consoleErrors } = trackConsoleAndPageErrors(page)

      const nav = page.getByRole('navigation', { name: '租户工作区导航' })
      await expect(nav.getByRole('link', { name: '数据字典' })).toHaveCount(0)
      await expect(nav.getByRole('link', { name: '系统参数' })).toHaveCount(0)

      for (const forbidden of ['/system/dictionaries', '/system/settings']) {
        await page.goto(forbidden)
        await expect(page.getByRole('region', { name: '无权限访问' })).toBeVisible()
      }

      // 个人中心对任何已登录工作区用户可用
      await page.goto('/profile')
      await expect(page.getByTestId('profile-account-card')).toBeVisible()
      await expect(page.getByTestId('profile-employee-card')).toBeVisible()

      expect(pageErrors).toEqual([])
      expect(consoleErrors).toEqual([])
    } finally {
      await limitedCtx.close()
    }

    // 2) 四页亮暗模式全屏截图与控制台零报错验收
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await adminCtx.newPage()

      await loginWithPassword(page, seed.adminUsername, currentAdminPassword)
      await enterPlatformFromSelectTenant(page)
      const { pageErrors, consoleErrors } = trackConsoleAndPageErrors(page)

      const platformPages: Array<{ path: string; slug: string; waitTestId: string }> = [
        {
          path: '/platform/settings',
          slug: 'platform-settings',
          waitTestId: 'setting-item-security.password_min_length',
        },
        { path: '/platform/profile', slug: 'platform-profile', waitTestId: 'profile-account-card' },
      ]

      for (const spec of platformPages) {
        await page.goto(spec.path)
        await expect(page.getByTestId(spec.waitTestId)).toBeVisible()
        await page.screenshot({
          path: resolve(SCREENSHOTS_DIR, `${spec.slug}-light.png`),
          fullPage: true,
          animations: 'disabled',
        })

        await page.getByRole('button', { name: '切换至暗色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
        await page.screenshot({
          path: resolve(SCREENSHOTS_DIR, `${spec.slug}-dark.png`),
          fullPage: true,
          animations: 'disabled',
        })

        await page.getByRole('button', { name: '切换至亮色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')
      }

      // 切到租户工作区，截图数据字典与租户系统参数亮暗模式
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.alphaName) }).click()
      await expect(page).toHaveURL(/\/system\//)

      const tenantPages: Array<{ path: string; slug: string; waitTestId: string }> = [
        { path: '/system/dictionaries', slug: 'tenant-dictionaries', waitTestId: 'dictionary-type-detail-header' },
        { path: '/system/settings', slug: 'tenant-settings', waitTestId: 'setting-item-session.idle_timeout_seconds' },
      ]

      for (const spec of tenantPages) {
        await page.goto(spec.path)
        await expect(page.getByTestId(spec.waitTestId)).toBeVisible()
        await page.screenshot({
          path: resolve(SCREENSHOTS_DIR, `${spec.slug}-light.png`),
          fullPage: true,
          animations: 'disabled',
        })

        await page.getByRole('button', { name: '切换至暗色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
        await page.screenshot({
          path: resolve(SCREENSHOTS_DIR, `${spec.slug}-dark.png`),
          fullPage: true,
          animations: 'disabled',
        })

        await page.getByRole('button', { name: '切换至亮色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')
      }

      expect(pageErrors).toEqual([])
      expect(consoleErrors).toEqual([])
    } finally {
      await adminCtx.close()
    }
  })
})
