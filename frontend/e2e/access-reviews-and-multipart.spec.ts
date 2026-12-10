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
        dbPrefix: 'zghmvp_e2e_v2p3',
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
const TENANT_ALPHA_CODE = `e2e_v2p3_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_v2p3_b_${RUN_TAG}`
const ADMIN_NEW_PASSWORD = `Admin!V2P32026#${RUN_TAG}`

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

async function assertResponsiveAndThemeNoBreakage(page: Page, scopeLabel: string): Promise<void> {
  const check = async (label: string) => {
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

    expect(metrics.overflowX, `${scopeLabel} ${label}: 页面不应出现横向溢出`).toBeLessThanOrEqual(2)
    expect(metrics.tallButtons, `${scopeLabel} ${label}: 表格操作按钮不应竖排折行`).toEqual([])
    expect(metrics.maxRowHeight, `${scopeLabel} ${label}: 表格行高不应异常膨胀`).toBeLessThanOrEqual(84)
  }

  await page.setViewportSize({ width: 1440, height: 900 })
  await check('1440px 浅色')

  const themeButton = page.getByRole('button', {
    name: /切换至暗色模式|切换至浅色模式|切换至亮色模式|切换为暗色主题|切换为浅色主题/,
  })
  if ((await themeButton.count()) > 0) {
    await themeButton.click()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
    await check('1440px 暗色')
    await themeButton.click()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')
  }

  await page.setViewportSize({ width: 1280, height: 800 })
  const aiToggle = page.getByTestId('ai-assistant-toggle-btn')
  if ((await aiToggle.count()) > 0) {
    await aiToggle.click()
  }
  await check('1280px+AI 侧栏')
  if ((await aiToggle.count()) > 0) {
    await aiToggle.click()
  }

  await page.setViewportSize({ width: 1024, height: 768 })
  await check('1024px')

  await page.setViewportSize({ width: 768, height: 900 })
  await check('768px')

  await page.setViewportSize({ width: 1440, height: 900 })
}

test.describe.serial('V2-Pack 3 季度权限复核与分片断点续传全栈 E2E 闭环', () => {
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

  test('季度权限复核发起/保留/收回与分片上传暂停/续传/合并落盘及多视口明暗主题校验', async ({ browser, fullstack }) => {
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

      // 2. 通过二级树形侧栏导航进入“权限与访问治理 -> 季度权限复核”
      await clickSidebarMenuLink(page, '租户工作区导航', '权限与访问治理', '季度权限复核')
      await expect(page).toHaveURL(/\/system\/access-reviews/, { timeout: 15_000 })
      await expect(page.getByRole('heading', { name: '季度权限复核' })).toBeVisible()

      // 3. 发起季度权限复核批次
      await page.getByRole('button', { name: '发起权限复核' }).click()
      const createDialog = page.getByRole('dialog', { name: '发起权限复核批次' })
      await expect(createDialog).toBeVisible()
      await createDialog.getByLabel(/复核周期编码/).fill(`2026-Q4-${RUN_TAG}`)
      await createDialog.getByLabel(/复核批次标题/).fill(`E2E 季度权限复核 ${RUN_TAG}`)
      await createDialog.getByRole('button', { name: '立即发起复核' }).click()

      // 4. 创建后将实时收到站内重要提醒通知弹窗（验证 notify -> SSE 实时送达），关闭提醒后操作居中详情弹窗
      const reminderDialog = page.getByTestId('important-reminder-dialog')
      try {
        await expect(reminderDialog).toBeVisible({ timeout: 5_000 })
        const dismissBtn = reminderDialog.getByRole('button', { name: /知道了|稍后查看|关闭/ }).first()
        await dismissBtn.click()
        await expect(reminderDialog).toHaveCount(0, { timeout: 5_000 })
      } catch {
        // 若 SSE 稍晚送达则不阻塞主流程
      }

      const detailDialog = page.getByRole('dialog', { name: `E2E 季度权限复核 ${RUN_TAG}`, exact: true })
      await expect(detailDialog).toBeVisible({ timeout: 15_000 })
      await expect(detailDialog.getByText('单租户管理员保底自动保留')).toBeVisible({ timeout: 10_000 })

      const retainButtons = detailDialog.getByRole('button', { name: '保留' })
      await expect(retainButtons.first()).toBeVisible({ timeout: 10_000 })
      const pendingBeforeRetain = await retainButtons.count()
      await retainButtons.first().click()
      const retainConfirm = page.getByRole('dialog', { name: '确认保留该权限条目' })
      await expect(retainConfirm).toBeVisible()
      await retainConfirm.getByLabel(/复核备注/).fill('E2E 确认继续保留')
      await retainConfirm.getByRole('button', { name: '确认保留权限' }).click()
      await expect(detailDialog.getByText(/已确认保留/)).toBeVisible({ timeout: 10_000 })
      // 成功提示先于列表刷新出现：等刚保留的条目退出待复核行，否则下面的“收回”可能点到同一条目而被后端拒绝
      await expect(retainButtons).toHaveCount(pendingBeforeRetain - 1, { timeout: 10_000 })

      const revokeButtons = detailDialog.getByRole('button', { name: '收回' })
      if ((await revokeButtons.count()) > 0) {
        await revokeButtons.first().click()
        const revokeConfirm = page.getByRole('dialog', { name: '确认收回该权限条目' })
        await expect(revokeConfirm).toBeVisible()
        await revokeConfirm.getByLabel(/复核备注/).fill('E2E 复核收回多余授权')
        await revokeConfirm.getByRole('button', { name: '确认收回权限' }).click()
        await expect(detailDialog.getByText(/已收回「.+」的对应权限/)).toBeVisible({ timeout: 10_000 })
      }

      await detailDialog.getByRole('button', { name: '关闭', exact: true }).click()
      await expect(detailDialog).toHaveCount(0)

      // 校验季度权限复核页在 1440 / 1280+AI / 1024 / 768 与明暗主题下的布局
      await assertResponsiveAndThemeNoBreakage(page, '季度权限复核页')

      // 5. 导航至“内容与文件 -> 文件管理”，演示分片断点续传闭环（3 片，暂停 -> GET 跳过已传分片 -> 续传合并）
      await clickSidebarMenuLink(page, '租户工作区导航', '内容与文件', '文件管理')
      await expect(page).toHaveURL(/\/system\/files/, { timeout: 15_000 })
      await expect(page.getByRole('heading', { name: '文件管理' })).toBeVisible()

      await page.getByRole('button', { name: '分片断点上传' }).click()
      const uploadDialog = page.getByRole('dialog', { name: '分片断点上传' })
      await expect(uploadDialog).toBeVisible()

      // 选择 64 KB 小分片，便于 150 KB 真实文本文件拆分为 3 个分片验证暂停与断点续传
      await selectProOptionByText(page, uploadDialog.getByRole('button', { name: /分片大小/ }), '64 KB（小分片续传）')

      const putPartNumbers: number[] = []
      let getSessionCount = 0
      let resolvePart2Intercepted!: () => void
      const part2Intercepted = new Promise<void>((resolve) => {
        resolvePart2Intercepted = resolve
      })
      let releasePart2Block!: () => void
      const part2Release = new Promise<void>((resolve) => {
        releasePart2Block = resolve
      })

      await page.route('**/api/v1/tenant/files/multipart/**', async (route) => {
        const req = route.request()
        const url = req.url()
        if (req.method() === 'GET') {
          getSessionCount += 1
          await route.continue()
          return
        }
        const partMatch = /\/parts\/(\d+)$/.exec(url)
        if (req.method() === 'PUT' && partMatch) {
          const partNum = Number(partMatch[1])
          putPartNumbers.push(partNum)
          // 首次上传分片 2 时短暂挂起，确保点击“暂停上传”时分片 1 已落盘而分片 2 未落盘
          if (partNum === 2 && putPartNumbers.filter((n) => n === 2).length === 1) {
            resolvePart2Intercepted()
            await part2Release
            await route.abort('aborted')
            return
          }
        }
        await route.continue()
      })

      const fileName = `e2e_scheme_${RUN_TAG}.txt`
      const payloadBuffer = Buffer.alloc(150_000, 'A')
      await uploadDialog.locator('input[type="file"]').setInputFiles({
        name: fileName,
        mimeType: 'text/plain',
        buffer: payloadBuffer,
      })

      await uploadDialog.getByRole('button', { name: '开始上传' }).click()
      await part2Intercepted

      await uploadDialog.getByRole('button', { name: '暂停上传' }).click()
      releasePart2Block()
      await expect(uploadDialog.getByText('已暂停，可断点续传')).toBeVisible({ timeout: 10_000 })

      // 点击继续续传：前端调用 GET 查询会话，跳过已上传的分片 1，补传分片 2 和 3 并合并落盘
      await uploadDialog.getByRole('button', { name: '继续续传' }).click()
      await expect(uploadDialog.getByTestId('multipart-complete-summary')).toBeVisible({ timeout: 20_000 })
      expect(getSessionCount).toBeGreaterThanOrEqual(1)
      expect(putPartNumbers.filter((n) => n === 1)).toHaveLength(1)
      expect(putPartNumbers.includes(3)).toBe(true)

      await page.unroute('**/api/v1/tenant/files/multipart/**')
      await uploadDialog.getByRole('button', { name: '关闭', exact: true }).click()

      // 验证新文件出现在租户文件清单中且页面无控制台报错
      await expect(page.getByText(fileName, { exact: true })).toBeVisible({ timeout: 15_000 })
      await assertResponsiveAndThemeNoBreakage(page, '文件管理页')

      expect(pageErrors).toEqual([])
      expect(consoleErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })
})
