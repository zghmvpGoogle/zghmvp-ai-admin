import { randomBytes } from 'node:crypto'
import { mkdirSync } from 'node:fs'
import { resolve } from 'node:path'

import { expect, test as base, type Browser, type BrowserContext, type Locator, type Page } from '@playwright/test'

import {
  isProcessGroupAlive,
  startFullstackEnv,
  type FullstackEnv,
  type S5aAuditorSeedResult,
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
        dbPrefix: 'zghmvp_e2e_s5a',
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
const TENANT_ALPHA_CODE = `e2e_s5a_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_s5a_b_${RUN_TAG}`
const TENANT_PROV_CODE = `e2e_s5a_p_${RUN_TAG}`
const SCREENSHOTS_DIR = resolve(process.cwd(), 'e2e-diagnostics', 's5a-screenshots')

const PASSWORDS = {
  admin: `AdminS5a!2026#${RUN_TAG}`,
  secondAdminInitial: '',
  secondAdmin: `SecAdminS5a!2026#${RUN_TAG}`,
  wangFang: `WangFangS5a!2026#${RUN_TAG}`,
  chenJing: `ChenJingS5a!2026#${RUN_TAG}`,
  chenJingNew: `ChenJingS5aNew!2026#${RUN_TAG}`,
  zhangMing: `ZhangMingS5a!2026#${RUN_TAG}`,
  zhaoLei: `ZhaoLeiS5a!2026#${RUN_TAG}`,
  goldenR4: `GoldenR4S5a!2026#${RUN_TAG}`,
  sunLin: `SunLinS5a!2026#${RUN_TAG}`,
}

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

async function enterTenantByCode(page: Page, tenantCode: string): Promise<void> {
  await expect(page).toHaveURL(/\/select-tenant$/)
  await page.getByTestId(`tenant-card-${tenantCode}`).click()
}

function readJwtIssuedAtSecond(accessToken: string): number {
  const parts = accessToken.split('.')
  if (parts.length < 2 || !parts[1]) {
    throw new Error('无效 JWT 格式')
  }
  const payload = JSON.parse(Buffer.from(parts[1], 'base64url').toString('utf8')) as { iat?: unknown }
  if (typeof payload.iat !== 'number') {
    throw new Error('JWT 缺少 iat 声明')
  }
  return payload.iat
}

async function selectHeroUiOption(page: Page, scope: Locator, triggerName: RegExp, optionText: string): Promise<void> {
  await scope.getByRole('button', { name: triggerName }).click()
  const listbox = page.getByRole('listbox')
  await expect(listbox).toBeVisible()
  await listbox.getByRole('option', { name: new RegExp(optionText) }).click()
}

function assertNoSensitiveServerInfo(
  text: string,
  headers: Record<string, string>,
  forbiddenTokens: readonly string[],
) {
  const serializedHeaders = Object.entries(headers)
    .map(([k, v]) => `${k}: ${v}`)
    .join('\n')
  const combined = `${text}\n${serializedHeaders}`
  expect(combined).not.toMatch(/\/(?:tmp|var|Users|home|opt|srv)\//)
  expect(combined).not.toContain('zghmvp-e2e-storage')
  for (const token of forbiddenTokens) {
    if (token) {
      expect(combined).not.toContain(token)
    }
  }
}

test.describe
  .serial('文件、SSE、任务中心与审计切片 S5A 全栈端到端验收（真实 uvicorn ×2 + worker + PostgreSQL 18）', () => {
  test.describe.configure({ timeout: 120_000 })

  let seed!: Slice3aGoldenSeedResult
  let auditorSeed!: S5aAuditorSeedResult
  const secondAdminUsername = `plat_s5a_${RUN_TAG}`

  test.beforeAll(async ({ fullstack }) => {
    // Playwright 的 describe.configure({ timeout }) 不自动延长 beforeAll 钩子，显式放宽至 150s
    test.setTimeout(150_000)
    expect(fullstack.workerPid).not.toBeNull()
    expect(isProcessGroupAlive(fullstack.workerPid)).toBe(true)
    expect(fullstack.secondaryBackendPid).not.toBeNull()
    expect(fullstack.secondaryBackendPid).not.toBe(fullstack.backendPid)
    expect(isProcessGroupAlive(fullstack.secondaryBackendPid)).toBe(true)
    expect(fullstack.secondaryBackendURL).not.toBeNull()
    expect(fullstack.secondaryBaseURL).not.toBeNull()

    seed = await fullstack.seedSlice3aGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })
    auditorSeed = await fullstack.seedS5aAuditor(TENANT_ALPHA_CODE)

    const secondAdmin = await fullstack.createPlatformAdmin({
      username: secondAdminUsername,
      displayName: '第二平台管理员',
      email: `${secondAdminUsername}@example.com`,
    })
    PASSWORDS.secondAdminInitial = secondAdmin.initialPassword

    // 批量补足 105 名员工（后续在平台参数中将 export.sync_max_rows 调为 100 即可在 <1s 内触发真实异步导出）
    const bulkCreated = await fullstack.seedSlice3aBulkEmployees({
      tenantCode: TENANT_ALPHA_CODE,
      departmentName: '销售一部',
      count: 105,
    })
    expect(bulkCreated).toBe(105)
  })

  test('场景 1：双标签页访问令牌与 SSE 同时到期恢复——全局仅 1 次刷新请求，会话保持 active 且零 AUTH_SESSION_REVOKED', async ({
    browser,
    fullstack,
  }) => {
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const tabA = await adminCtx.newPage()
      const { pageErrors: tabAErrors } = trackConsoleAndPageErrors(tabA)
      let latestAccessToken = ''

      tabA.on('response', async (resp) => {
        if (
          (resp.url().endsWith('/api/v1/session/platform') || resp.url().endsWith('/api/v1/session/refresh')) &&
          resp.status() === 200
        ) {
          try {
            const body = (await resp.json()) as { access_token?: string }
            if (typeof body.access_token === 'string') {
              latestAccessToken = body.access_token
            }
          } catch {
            // ignore non-json
          }
        }
      })

      const adminInitPwd = seed.initialPasswords[seed.adminUsername]
      if (!adminInitPwd) {
        throw new Error('缺少种子平台管理员初始密码')
      }
      await loginAndCompleteFirstPasswordChange(tabA, {
        username: seed.adminUsername,
        initialPassword: adminInitPwd,
        newPassword: PASSWORDS.admin,
      })
      await enterPlatformFromSelectTenant(tabA)

      // 经正规平台配置保存接口调短访问令牌有效期（300s 最小合法值）并将同步导出阈值调为 100 行
      expect(latestAccessToken).not.toBe('')
      const settingsGetResp = await tabA.request.get(`${fullstack.backendURL}/api/v1/platform/settings`, {
        headers: { Authorization: `Bearer ${latestAccessToken}` },
      })
      expect(settingsGetResp.status()).toBe(200)
      const settingsSnapshot = (await settingsGetResp.json()) as { config_version: number }
      const settingsPutResp = await tabA.request.put(`${fullstack.backendURL}/api/v1/platform/settings`, {
        headers: {
          Authorization: `Bearer ${latestAccessToken}`,
          'Content-Type': 'application/json',
        },
        data: {
          expected_version: settingsSnapshot.config_version,
          changes: [
            { key: 'session.access_token_ttl_seconds', action: 'set', value: 300 },
            { key: 'export.sync_max_rows', action: 'set', value: 100 },
          ],
        },
      })
      expect(settingsPutResp.status()).toBe(200)

      // 标签页 A 与标签页 B 同处平台任务中心，并确认真实 SSE 连接就绪
      const tabASseReady = tabA.waitForResponse(
        (res) => res.url().includes('/api/v1/events/stream') && res.status() === 200,
      )
      await tabA.goto('/platform/tasks')
      await tabASseReady
      await expect(tabA.getByRole('heading', { name: '我的任务' })).toBeVisible()

      const tabB = await adminCtx.newPage()
      const { pageErrors: tabBErrors } = trackConsoleAndPageErrors(tabB)
      const tabBRefreshPromise = tabB.waitForResponse(
        (res) =>
          res.url().endsWith('/api/v1/session/refresh') && res.request().method() === 'POST' && res.status() === 200,
      )
      const tabBSseReady = tabB.waitForResponse(
        (res) => res.url().includes('/api/v1/events/stream') && res.status() === 200,
      )
      await tabB.goto('/platform/tasks')
      const tabBRefreshResp = await tabBRefreshPromise
      const bootstrapToken = ((await tabBRefreshResp.json()) as { access_token: string }).access_token
      const bootstrapIat = readJwtIssuedAtSecond(bootstrapToken)
      await tabBSseReady
      await expect(tabB.getByRole('heading', { name: '我的任务' })).toBeVisible()

      // 等待跨过当前整秒，确保真实后端刷新出的新 JWT iat 严格递增
      await expect
        .poll(() => Math.floor(Date.now() / 1000), { timeout: 3_000, intervals: [50] })
        .toBeGreaterThan(bootstrapIat)

      // 从双标签页均就绪后开始精确统计 POST /api/v1/session/refresh 与 AUTH_SESSION_REVOKED
      const refreshRequests: string[] = []
      const revokedCodes: string[] = []
      adminCtx.on('request', (req) => {
        if (req.url().endsWith('/api/v1/session/refresh') && req.method() === 'POST') {
          refreshRequests.push(req.url())
        }
      })
      adminCtx.on('response', async (resp) => {
        if (resp.status() === 401) {
          try {
            const payload = (await resp.json()) as { code?: string }
            if (payload.code === 'AUTH_SESSION_REVOKED') {
              revokedCodes.push(payload.code)
            }
          } catch {
            // ignore
          }
        }
      })

      // 构造双标签页同步屏障：同时向两页的 API 请求返回 401 AUTH_TOKEN_EXPIRED，同时模拟 SSE 到期重连
      let arrivedCount = 0
      let releaseBarrier!: () => void
      const barrierReady = new Promise<void>((resolvePromise) => {
        releaseBarrier = resolvePromise
      })
      const expiredBody = JSON.stringify({
        code: 'AUTH_TOKEN_EXPIRED',
        message: '访问令牌已过期，请刷新会话',
        detail: null,
      })

      let tabAIntercepted = false
      let tabBIntercepted = false
      const interceptOnce = async (which: 'A' | 'B', route: Parameters<Parameters<Page['route']>[1]>[0]) => {
        if (route.request().method() !== 'GET') {
          await route.continue()
          return
        }
        const already = which === 'A' ? tabAIntercepted : tabBIntercepted
        if (already) {
          await route.continue()
          return
        }
        if (which === 'A') {
          tabAIntercepted = true
        } else {
          tabBIntercepted = true
        }
        arrivedCount += 1
        if (arrivedCount === 2) {
          releaseBarrier()
        }
        await barrierReady
        await route.fulfill({
          status: 401,
          contentType: 'application/json',
          body: expiredBody,
        })
      }

      await tabA.route('**/api/v1/me/tasks*', (route) => interceptOnce('A', route))
      await tabB.route('**/api/v1/me/tasks*', (route) => interceptOnce('B', route))

      const tabARecovered = tabA.waitForResponse(
        (res) => res.url().includes('/api/v1/me/tasks') && res.request().method() === 'GET' && res.status() === 200,
      )
      const tabBRecovered = tabB.waitForResponse(
        (res) => res.url().includes('/api/v1/me/tasks') && res.request().method() === 'GET' && res.status() === 200,
      )

      // 两页同时点击刷新触发访问令牌到期，竞态汇入 Web Locks 单飞刷新
      await Promise.all([
        tabA.getByRole('button', { name: '刷新' }).click(),
        tabB.getByRole('button', { name: '刷新' }).click(),
      ])

      await Promise.all([tabARecovered, tabBRecovered])
      await tabA.unroute('**/api/v1/me/tasks*')
      await tabB.unroute('**/api/v1/me/tasks*')

      // 断言网络中严格只有 1 次刷新请求、无 AUTH_SESSION_REVOKED
      expect(refreshRequests).toHaveLength(1)
      expect(revokedCodes).toEqual([])

      // 两页刷新后均可继续正常请求真实接口
      const postRefreshA = tabA.waitForResponse((res) => res.url().includes('/api/v1/me/tasks') && res.status() === 200)
      const postRefreshB = tabB.waitForResponse((res) => res.url().includes('/api/v1/me/tasks') && res.status() === 200)
      await Promise.all([
        tabA.getByRole('button', { name: '刷新' }).click(),
        tabB.getByRole('button', { name: '刷新' }).click(),
      ])
      await Promise.all([postRefreshA, postRefreshB])
      expect(revokedCodes).toEqual([])

      // 平台库会话状态仍为 active
      const sessions = await fullstack.inspectPlatformSessions(seed.adminUsername)
      expect(sessions.activeCount).toBeGreaterThanOrEqual(1)
      expect(sessions.latestStatus).toBe('active')

      expect(tabAErrors).toEqual([])
      expect(tabBErrors).toEqual([])
    } finally {
      await adminCtx.close()
    }
  })

  test('场景 2：异步导出经 SSE 实时推进（零周期轮询）→ 下载成功；技术故障可重试完成；权限变更失败无重试按钮', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)

    // 1) 王芳发起 >100 行异步导出：ExportDialog 通过 SSE 实时推进并下载，断言无周期 GET /exports/:id 轮询
    const wfCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await wfCtx.newPage()
      const { pageErrors } = trackConsoleAndPageErrors(page)

      const wfInitPwd = seed.initialPasswords.wang_fang
      if (!wfInitPwd) {
        throw new Error('缺少 wang_fang 初始密码')
      }
      await loginAndCompleteFirstPasswordChange(page, {
        username: 'wang_fang',
        initialPassword: wfInitPwd,
        newPassword: PASSWORDS.wangFang,
      })
      await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

      let exportPollGetCount = 0
      page.on('request', (req) => {
        if (req.method() === 'GET' && /\/api\/v1\/tenant\/users\/exports\/[^/]+$/.test(new URL(req.url()).pathname)) {
          exportPollGetCount += 1
        }
      })

      await page.getByRole('button', { name: '导出' }).click()
      const exportDialog = page.getByRole('dialog')
      const createRespPromise = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/tenant/users/exports') && res.request().method() === 'POST',
      )
      const downloadPromise = page.waitForEvent('download', { timeout: 60_000 })
      await exportDialog.getByRole('button', { name: '确认导出' }).click()
      const createResp = await createRespPromise
      expect(createResp.status()).toBe(202)

      const download = await downloadPromise
      expect(download.suggestedFilename()).toMatch(/\.xlsx$/i)
      await expect(exportDialog.getByText('导出成功，已开始下载')).toBeVisible()
      // SSE 驱动：绝不出现周期轮询（最多 1 次终态校准 GET）
      expect(exportPollGetCount).toBeLessThanOrEqual(1)
      await exportDialog.getByRole('button', { name: '完成' }).click()

      // 2) 注入技术性故障触发器 → 发起异步导出 → 任务中心展示中文原因 → 移除触发器 → 点击“重试”完成
      await fullstack.installExportTechFailTrigger(TENANT_ALPHA_CODE)
      try {
        await page.getByRole('button', { name: '导出' }).click()
        const dialog2 = page.getByRole('dialog')
        const createFailResp = page.waitForResponse(
          (res) => res.url().endsWith('/api/v1/tenant/users/exports') && res.request().method() === 'POST',
        )
        await dialog2.getByRole('button', { name: '确认导出' }).click()
        expect((await createFailResp).status()).toBe(202)
        await expect(dialog2.getByRole('alert')).toBeVisible({ timeout: 30_000 })
        await dialog2.getByRole('button', { name: '取消' }).click()
      } finally {
        await fullstack.removeExportTechFailTrigger(TENANT_ALPHA_CODE)
      }

      // 前往任务中心确认失败行展示中文安全提示与“重试”按钮
      await page.goto('/tasks')
      await expect(page.getByRole('heading', { name: '我的任务' })).toBeVisible()
      const failedRow = page
        .getByRole('grid', { name: '任务中心列表' })
        .getByRole('row')
        .filter({ hasText: '失败' })
        .first()
      await expect(failedRow).toBeVisible({ timeout: 15_000 })
      await expect(failedRow).toContainText(/稍后重试|失败/)
      const retryBtn = failedRow.getByRole('button', { name: '重试' })
      await expect(retryBtn).toBeVisible()

      await retryBtn.click()
      await expect(page.getByText(/已重新提交任务/)).toBeVisible()
      // 等待 worker 重试后经 SSE 实时更新为“已完成”且出现“下载结果”按钮
      await expect(
        page.getByRole('grid', { name: '任务中心列表' }).getByRole('row').filter({ hasText: '失败' }),
      ).toHaveCount(0, { timeout: 30_000 })

      expect(pageErrors).toEqual([])
    } finally {
      await wfCtx.close()
    }

    // 3) 权限变化失败 → 不可重试（张明发起异步导出，触发器在 worker 认领瞬间撤销角色分配 → 任务中心显示“导出权限已变化”且无“重试”按钮）
    const zmCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await zmCtx.newPage()
      const { pageErrors } = trackConsoleAndPageErrors(page)

      const zmInitPwd = seed.initialPasswords.zhang_ming
      if (!zmInitPwd) {
        throw new Error('缺少 zhang_ming 初始密码')
      }
      await loginAndCompleteFirstPasswordChange(page, {
        username: 'zhang_ming',
        initialPassword: zmInitPwd,
        newPassword: PASSWORDS.zhangMing,
      })
      await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

      await fullstack.installExportPermRevokeTrigger(TENANT_ALPHA_CODE)
      try {
        await page.getByRole('button', { name: '导出' }).click()
        const dialog = page.getByRole('dialog')
        const createResp = page.waitForResponse(
          (res) => res.url().endsWith('/api/v1/tenant/users/exports') && res.request().method() === 'POST',
        )
        await dialog.getByRole('button', { name: '确认导出' }).click()
        expect((await createResp).status()).toBe(202)
        await expect(dialog.getByText(/导出权限已变化/)).toBeVisible({ timeout: 30_000 })
        await dialog.getByRole('button', { name: '取消' }).click()
      } finally {
        await fullstack.removeExportPermRevokeTrigger(TENANT_ALPHA_CODE)
      }

      await page.goto('/tasks')
      const permFailedRow = page
        .getByRole('grid', { name: '任务中心列表' })
        .getByRole('row')
        .filter({ hasText: '导出权限已变化' })
        .first()
      await expect(permFailedRow).toBeVisible({ timeout: 15_000 })
      await expect(permFailedRow.getByRole('button', { name: '重试' })).toHaveCount(0)

      expect(pageErrors).toEqual([])
    } finally {
      await zmCtx.close()
    }
  })

  test('场景 3 & 场景 5：跨租户文件下载越权拦截（404 NOT_FOUND + 零路径泄露）与切换租户 SSE 断流隔离', async ({
    browser,
    fullstack,
  }) => {
    const cjCtx = await openFreshContext(browser, fullstack.baseURL)
    let alphaExportId: string
    try {
      const page = await cjCtx.newPage()
      const { pageErrors } = trackConsoleAndPageErrors(page)

      let currentTenantToken = ''
      page.on('response', async (resp) => {
        if (
          (resp.url().endsWith('/api/v1/session/tenant') || resp.url().endsWith('/api/v1/session/refresh')) &&
          resp.status() === 200
        ) {
          try {
            const data = (await resp.json()) as { access_token?: string }
            if (typeof data.access_token === 'string') {
              currentTenantToken = data.access_token
            }
          } catch {
            // ignore
          }
        }
      })

      const cjInitPwd = seed.initialPasswords.chen_jing
      if (!cjInitPwd) {
        throw new Error('缺少 chen_jing 初始密码')
      }
      await loginAndCompleteFirstPasswordChange(page, {
        username: 'chen_jing',
        initialPassword: cjInitPwd,
        newPassword: PASSWORDS.chenJing,
      })
      await enterTenantByCode(page, TENANT_ALPHA_CODE)
      await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

      // 陈静在租户 A 发起异步导出并记录 alphaExportId
      await page.getByRole('button', { name: '导出' }).click()
      const exportDialog = page.getByRole('dialog')
      const createRespPromise = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/tenant/users/exports') && res.request().method() === 'POST',
      )
      const downloadPromise = page.waitForEvent('download', { timeout: 60_000 })
      await exportDialog.getByRole('button', { name: '确认导出' }).click()
      const createResp = await createRespPromise
      expect(createResp.status()).toBe(202)
      const createdBody = (await createResp.json()) as { export_id: string }
      alphaExportId = createdBody.export_id
      expect(alphaExportId).toBeTruthy()
      await downloadPromise
      await exportDialog.getByRole('button', { name: '完成' }).click()

      // 打开租户 A 的任务中心确认可见 A 的导出任务
      await page.goto('/tasks')
      await expect(
        page.getByRole('grid', { name: '任务中心列表' }).getByRole('row').filter({ hasText: '导出' }).first(),
      ).toBeVisible()

      // 场景 5：切到租户 B → 旧 SSE 断流，新 SSE 建连，A 的任务不出现在 B 的任务页与顶栏指示器
      const betaSsePromise = page.waitForResponse(
        (res) => res.url().includes('/api/v1/events/stream') && res.status() === 200,
      )
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.betaName) }).click()
      await betaSsePromise
      await expect(page.getByTestId('tenant-header-name')).toContainText(seed.betaName)

      await page.goto('/tasks')
      await expect(page.getByText('暂无任务记录')).toBeVisible()
      await page.getByTestId('task-indicator-trigger').click()
      await expect(page.getByText('暂无近期任务')).toBeVisible()
      await page.keyboard.press('Escape')

      // 场景 3a（无导出权限的 Beta 成员）：返回 403 且不含服务器路径或令牌
      expect(currentTenantToken).not.toBe('')
      const crossNoPermResp = await page.request.get(
        `${fullstack.backendURL}/api/v1/tenant/users/exports/${alphaExportId}/file`,
        { headers: { Authorization: `Bearer ${currentTenantToken}` } },
      )
      expect(crossNoPermResp.status()).toBe(403)
      assertNoSensitiveServerInfo(await crossNoPermResp.text(), crossNoPermResp.headers(), [currentTenantToken])

      expect(pageErrors).toEqual([])
    } finally {
      await cjCtx.close()
    }

    // 场景 3b：在租户 A 与 B 均具备导出权限的账号（admin）在 A 导出后切至 B，
    // 分别以自己 A 的导出编号与另一账号（chen_jing）A 的导出编号直调下载接口 → 均返回 404 NOT_FOUND 且零路径/令牌泄露
    const adminCrossCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await adminCrossCtx.newPage()
      let adminTenantToken = ''
      page.on('response', async (resp) => {
        if (
          (resp.url().endsWith('/api/v1/session/tenant') || resp.url().endsWith('/api/v1/session/refresh')) &&
          resp.status() === 200
        ) {
          try {
            const data = (await resp.json()) as { access_token?: string }
            if (typeof data.access_token === 'string') {
              adminTenantToken = data.access_token
            }
          } catch {
            // ignore
          }
        }
      })

      await loginWithPassword(page, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(page, TENANT_ALPHA_CODE)
      await expect(page).toHaveURL(/\/system\//)
      await page.goto('/system/users')
      await expect(page.getByRole('grid', { name: '员工列表' })).toBeVisible()

      // 同一账号在租户 A 发起异步导出并记录 adminAlphaExportId
      await page.getByRole('button', { name: '导出' }).click()
      const exportDialog = page.getByRole('dialog')
      const createRespPromise = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/tenant/users/exports') && res.request().method() === 'POST',
      )
      const downloadPromise = page.waitForEvent('download', { timeout: 60_000 })
      await exportDialog.getByRole('button', { name: '确认导出' }).click()
      const createResp = await createRespPromise
      expect(createResp.status()).toBe(202)
      const adminAlphaExportId = ((await createResp.json()) as { export_id: string }).export_id
      await downloadPromise
      await exportDialog.getByRole('button', { name: '完成' }).click()

      // 切换至租户 B
      const switchResp = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/session/tenant') && res.status() === 200,
      )
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.betaName) }).click()
      await switchResp
      await expect(page.getByTestId('tenant-header-name')).toContainText(seed.betaName)
      expect(adminTenantToken).not.toBe('')

      for (const targetExportId of [adminAlphaExportId, alphaExportId]) {
        const crossResp = await page.request.get(
          `${fullstack.backendURL}/api/v1/tenant/users/exports/${targetExportId}/file`,
          { headers: { Authorization: `Bearer ${adminTenantToken}` } },
        )
        expect(crossResp.status()).toBe(404)
        const respText = await crossResp.text()
        const respJson = JSON.parse(respText) as { code: string }
        expect(respJson.code).toBe('NOT_FOUND')
        assertNoSensitiveServerInfo(respText, crossResp.headers(), [adminTenantToken])
      }
    } finally {
      await adminCrossCtx.close()
    }
  })

  test('场景 4：撤销即断连——跨实例改密撤销其他会话、租户管理员停用成员、平台管理员强制下线均立即断连并回到登录页', async ({
    browser,
    fullstack,
  }) => {
    // 该场景含 3 组共 6 个独立浏览器上下文且首次命中第二实例 Vite 冷编译，放宽至 150s
    test.setTimeout(150_000)
    const secondaryBase = fullstack.secondaryBaseURL ?? fullstack.baseURL

    // 4a) 同一账号（chen_jing）在实例 A 保持 SSE，在第二浏览器上下文（实例 B）修改密码 → 实例 A 立即收到 session_closed 并回 /login
    const ctxA = await openFreshContext(browser, fullstack.baseURL)
    const ctxB = await openFreshContext(browser, secondaryBase)
    try {
      const pageA = await ctxA.newPage()
      const sseReadyA = pageA.waitForResponse(
        (res) => res.url().includes('/api/v1/events/stream') && res.status() === 200,
      )
      await loginWithPassword(pageA, 'chen_jing', PASSWORDS.chenJing)
      await enterTenantByCode(pageA, TENANT_ALPHA_CODE)
      await sseReadyA

      const pageB = await ctxB.newPage()
      await loginWithPassword(pageB, 'chen_jing', PASSWORDS.chenJing)
      await enterTenantByCode(pageB, TENANT_ALPHA_CODE)
      await pageB.goto('/profile')
      await pageB.getByRole('button', { name: '修改密码' }).click()
      const pwdDialog = pageB.getByRole('dialog')
      await pwdDialog.getByPlaceholder('请输入当前密码').fill(PASSWORDS.chenJing)
      await pwdDialog.getByPlaceholder('请输入新密码').fill(PASSWORDS.chenJingNew)
      await pwdDialog.getByPlaceholder('请再次输入新密码').fill(PASSWORDS.chenJingNew)
      await pwdDialog.getByRole('button', { name: '确认修改密码' }).click()

      // 实例 A 无需手动点击任何按钮，通过跨实例 PostgreSQL NOTIFY -> SSE session_closed 立即回到登录页
      await expect(pageA).toHaveURL(/\/login$/, { timeout: 15_000 })
    } finally {
      await ctxA.close()
      await ctxB.close()
    }

    // 4b) 租户管理员停用 zhao_lei 成员关系 → zhao_lei 的 SSE 立即断开并回到登录页
    const zlCtx = await openFreshContext(browser, fullstack.baseURL)
    const adminTenantCtx = await openFreshContext(browser, secondaryBase)
    try {
      const zlPage = await zlCtx.newPage()
      const zlInitPwd = seed.initialPasswords.zhao_lei
      if (!zlInitPwd) {
        throw new Error('缺少 zhao_lei 初始密码')
      }
      const zlSseReady = zlPage.waitForResponse(
        (res) => res.url().includes('/api/v1/events/stream') && res.status() === 200,
      )
      await loginAndCompleteFirstPasswordChange(zlPage, {
        username: 'zhao_lei',
        initialPassword: zlInitPwd,
        newPassword: PASSWORDS.zhaoLei,
      })
      await zlSseReady

      const adminPage = await adminTenantCtx.newPage()
      await loginWithPassword(adminPage, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(adminPage, TENANT_ALPHA_CODE)
      await expect(adminPage).toHaveURL(/\/system\//)
      await adminPage.goto('/system/users')
      await expect(adminPage.getByRole('grid', { name: '员工列表' })).toBeVisible()

      await adminPage.getByLabel('关键字').fill('zhao_lei')
      await adminPage.getByRole('button', { name: '查询' }).click()
      const zlRow = adminPage.getByRole('grid', { name: '员工列表' }).getByRole('row').filter({ hasText: 'zhao_lei' })
      await expect(zlRow).toBeVisible()
      await zlRow.getByRole('button', { name: '停用' }).click()
      await adminPage.getByRole('alertdialog').getByRole('button', { name: '确认停用' }).click()

      // zhao_lei 无需点击即通过 SSE session_closed 回到登录页
      await expect(zlPage).toHaveURL(/\/login$/, { timeout: 15_000 })
    } finally {
      await zlCtx.close()
      await adminTenantCtx.close()
    }

    // 4c) 平台管理员强制下线（重置密码/停用）另一平台管理员 → 另一平台管理员 SSE 立即断开并回登录页
    const secAdminCtx = await openFreshContext(browser, fullstack.baseURL)
    const priAdminCtx = await openFreshContext(browser, secondaryBase)
    try {
      const secPage = await secAdminCtx.newPage()
      const secSseReady = secPage.waitForResponse(
        (res) => res.url().includes('/api/v1/events/stream') && res.status() === 200,
      )
      await loginAndCompleteFirstPasswordChange(secPage, {
        username: secondAdminUsername,
        initialPassword: PASSWORDS.secondAdminInitial,
        newPassword: PASSWORDS.secondAdmin,
      })
      await secSseReady

      const priPage = await priAdminCtx.newPage()
      await loginWithPassword(priPage, seed.adminUsername, PASSWORDS.admin)
      await enterPlatformFromSelectTenant(priPage)
      await priPage.goto('/platform/admins')

      const secRow = priPage
        .getByRole('grid', { name: '平台管理员列表' })
        .getByRole('row')
        .filter({ hasText: secondAdminUsername })
      await expect(secRow).toBeVisible()
      await secRow.getByRole('button', { name: '强制下线' }).click()
      await priPage.getByRole('alertdialog').getByRole('button', { name: '确认强制下线' }).click()

      await expect(secPage).toHaveURL(/\/login$/, { timeout: 15_000 })
    } finally {
      await secAdminCtx.close()
      await priAdminCtx.close()
    }
  })

  test('场景 6：平台开通租户——6 步开通进度抽屉经 SSE 实时推进至就绪（无周期轮询），平台任务中心同步显示', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      const { pageErrors } = trackConsoleAndPageErrors(page)

      await loginWithPassword(page, seed.adminUsername, PASSWORDS.admin)
      await enterPlatformFromSelectTenant(page)

      const sseReady = page.waitForResponse(
        (res) => res.url().includes('/api/v1/events/stream') && res.status() === 200,
      )
      await page.goto('/platform/tenants')
      await sseReady

      let provisioningGetCount = 0
      const provisioningGetTimestamps: number[] = []
      page.on('request', (req) => {
        if (
          req.method() === 'GET' &&
          /\/api\/v1\/platform\/tenants\/[^/]+\/provisioning$/.test(new URL(req.url()).pathname)
        ) {
          provisioningGetCount += 1
          provisioningGetTimestamps.push(Date.now())
        }
      })

      await page.getByRole('button', { name: '开通租户' }).click()
      const drawer = page.getByRole('dialog')
      await drawer.getByPlaceholder('如 alpha、sales_team').fill(TENANT_PROV_CODE)
      await drawer.getByPlaceholder('如 阿尔法事业部').fill('S5A 实时开通租户')
      await selectHeroUiOption(page, drawer, /绑定套餐|请选择启用中的功能套餐/, 's3a_e2e_plan')
      await drawer.getByText('新建账号', { exact: true }).click()
      await drawer.getByPlaceholder('如 alpha_admin', { exact: true }).fill(`prov_adm_${RUN_TAG}`)
      await drawer.getByPlaceholder('如 张明', { exact: true }).fill('开通测试管理员')
      await drawer
        .getByPlaceholder('如 alpha_admin@example.com', { exact: true })
        .fill(`prov_adm_${RUN_TAG}@example.com`)
      await drawer.getByRole('button', { name: '提交开通' }).click()

      // 关闭一次性密码弹窗后进入实时开通进度抽屉
      const pwdModal = page.getByRole('dialog')
      await expect(pwdModal.getByRole('heading', { name: '初始管理员密码已生成' })).toBeVisible({ timeout: 15_000 })
      await pwdModal.getByRole('button', { name: '我已保存，关闭' }).click()

      // 抽屉内实时同步直至“已就绪”
      const progressDrawer = page.getByRole('dialog')
      await expect(progressDrawer.getByText('已就绪', { exact: true })).toBeVisible({ timeout: 60_000 })
      await progressDrawer.getByRole('button', { name: '关闭', exact: true }).click()

      // 进度由 SSE task.updated 驱动（每步最多 1 次按需拉取，不存在 2s 周期轮询风暴）
      expect(provisioningGetCount).toBeLessThanOrEqual(10)

      // 平台任务中心同步显示该租户开通任务
      await page.goto('/platform/tasks')
      await expect(
        page
          .getByRole('grid', { name: '任务中心列表' })
          .getByRole('row')
          .filter({ hasText: 'S5A 实时开通租户' })
          .first(),
      ).toBeVisible()

      expect(pageErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })

  test('场景 7：租户审计员查询/中文明细抽屉/带水印 .xlsx 导出并在数据访问审计查到导出记录；部门经理看不到审计菜单', async ({
    browser,
    fullstack,
  }) => {
    // 7a) 租户审计员 sun_lin
    const auditorCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await auditorCtx.newPage()
      const { pageErrors } = trackConsoleAndPageErrors(page)

      await loginAndCompleteFirstPasswordChange(page, {
        username: auditorSeed.username,
        initialPassword: auditorSeed.initialPassword,
        newPassword: PASSWORDS.sunLin,
      })
      await expect(page).toHaveURL(/\/system\/audit(?:\?.*)?$/)

      const table = page.getByRole('grid', { name: '租户审计日志列表' })
      await expect(table.getByRole('row').nth(1)).toBeVisible({ timeout: 15_000 })

      // 打开第一条记录的明细抽屉（中文标签展示）
      await table.getByRole('button', { name: '查看明细' }).first().click()
      const detailDialog = page.getByRole('dialog')
      await expect(detailDialog.getByText('审计日志明细')).toBeVisible()
      await detailDialog.getByRole('button', { name: '关闭', exact: true }).click()
      await expect(page.getByRole('dialog')).toHaveCount(0)

      // 导出带水印 .xlsx（二次确认提示“导出将记入审计并加水印”）
      await page.getByRole('button', { name: '导出' }).click()
      const confirmDialog = page.getByRole('alertdialog')
      await expect(confirmDialog).toContainText('导出将记入审计并加水印')

      const downloadPromise = page.waitForEvent('download', { timeout: 30_000 })
      await confirmDialog.getByRole('button', { name: '确认导出' }).click()
      const download = await downloadPromise
      const savedPath = await download.path()
      expect(savedPath).not.toBeNull()
      if (!savedPath) {
        throw new Error('未能获取审计导出文件路径')
      }

      // 解析 .xlsx 校验页眉、页脚与首行均含操作人水印
      const xlsxInfo = await fullstack.inspectXlsxWatermark(savedPath)
      expect(xlsxInfo.rowCount).toBeGreaterThanOrEqual(2)
      expect(xlsxInfo.headerText).toContain(auditorSeed.username)
      expect(xlsxInfo.footerText).toContain(auditorSeed.username)
      expect(xlsxInfo.firstRowValues.join(' ')).toContain(auditorSeed.username)

      // 切换至“数据访问审计”Tab，确认本次审计导出动作已记入审计
      await page.getByRole('tab', { name: '数据访问审计' }).click()
      await expect(
        page.getByRole('grid', { name: '租户审计日志列表' }).getByRole('row').filter({ hasText: '导出' }).first(),
      ).toBeVisible({ timeout: 15_000 })

      expect(pageErrors).toEqual([])
    } finally {
      await auditorCtx.close()
    }

    // 7b) 部门经理 wang_fang 看不到审计菜单且直达 /system/audit 显示无权限访问
    const mgrCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await mgrCtx.newPage()
      await loginWithPassword(page, 'wang_fang', PASSWORDS.wangFang)
      await expect(page).toHaveURL(/\/system\/users(?:\?.*)?$/)

      const nav = page.getByRole('navigation', { name: '租户工作区导航' })
      await expect(nav.getByRole('link', { name: '审计日志' })).toHaveCount(0)

      await page.goto('/system/audit')
      await expect(page.getByRole('region', { name: '无权限访问' })).toBeVisible()
    } finally {
      await mgrCtx.close()
    }
  })

  test('场景 8：留存期自动清理——13 个月前分区被删、5 个月前分区在最小 180 天配置下仍保留、过期文件清除且文件页用量下降', async ({
    browser,
    fullstack,
  }) => {
    // 预置 13 个月前与 5 个月前平台/租户分区及过期导出与超期暂存文件
    const fixture = await fullstack.prepareS5aRetentionFixture(TENANT_ALPHA_CODE)
    expect(fixture.usedBytesBefore).toBeGreaterThan(0)

    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      await loginWithPassword(page, seed.adminUsername, PASSWORDS.admin)

      // 经正规平台配置保存接口将平台与租户审计留存期临时调到最小合法值 180 天（验证自然 6 个月硬下限仍保护 5 个月前分区）
      const enterPlatformRespPromise = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/session/platform') && res.status() === 200,
      )
      await enterPlatformFromSelectTenant(page)
      const enterPlatformResp = await enterPlatformRespPromise
      const platformToken = ((await enterPlatformResp.json()) as { access_token: string }).access_token
      expect(platformToken).not.toBe('')

      const pSettingsGet = await page.request.get(`${fullstack.backendURL}/api/v1/platform/settings`, {
        headers: { Authorization: `Bearer ${platformToken}` },
      })
      expect(pSettingsGet.status()).toBe(200)
      const pSettingsJson = (await pSettingsGet.json()) as { config_version: number }
      const pSettingsPut = await page.request.put(`${fullstack.backendURL}/api/v1/platform/settings`, {
        headers: {
          Authorization: `Bearer ${platformToken}`,
          'Content-Type': 'application/json',
        },
        data: {
          expected_version: pSettingsJson.config_version,
          changes: [
            { key: 'retention.platform_audit_days', action: 'set', value: 180 },
            { key: 'retention.tenant_audit_days', action: 'set', value: 180 },
            { key: 'retention.data_access_audit_days', action: 'set', value: 180 },
          ],
        },
      })
      expect(pSettingsPut.status()).toBe(200)

      // 切入租户 Alpha 并打开文件管理页确认清理前已用字节展示
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.alphaName) }).click()
      await expect(page.getByTestId('tenant-header-name')).toContainText(seed.alphaName)

      await page.goto('/system/files')
      await expect(page.getByTestId('storage-usage-card')).toBeVisible()
      const usedBeforeText = await page.getByTestId('storage-used-bytes').textContent()
      expect(usedBeforeText).toBeTruthy()

      // 执行真实运维 CLI：uv run python -m app.cli retention run --tenant <code> 与 --platform
      const tenantCliOut = await fullstack.runRetentionCli({ tenantCode: TENANT_ALPHA_CODE })
      expect(tenantCliOut.exitCode, tenantCliOut.stderr).toBe(0)
      const platCliOut = await fullstack.runRetentionCli({ platform: true })
      expect(platCliOut.exitCode, platCliOut.stderr).toBe(0)

      // 核验分区存活、过期文件清理与用量下降
      const stateAfter = await fullstack.inspectS5aRetentionState({
        tenantCode: TENANT_ALPHA_CODE,
        platformPartitions: [fixture.platformOldPartition, fixture.platformKeepPartition],
        tenantPartitions: [
          fixture.tenantOpsOldPartition,
          fixture.tenantOpsKeepPartition,
          fixture.tenantAccessOldPartition,
          fixture.tenantAccessKeepPartition,
        ],
        fileIds: [fixture.expiredExportFileId, fixture.staleStagedFileId],
        diskPaths: [fixture.expiredExportDiskPath, fixture.staleStagedDiskPath],
      })

      // 13 个月前全删，未满自然 6 个月（5 个月前）全部保留
      expect(stateAfter.platformPartitions[fixture.platformOldPartition]).toBe(false)
      expect(stateAfter.platformPartitions[fixture.platformKeepPartition]).toBe(true)
      expect(stateAfter.tenantPartitions[fixture.tenantOpsOldPartition]).toBe(false)
      expect(stateAfter.tenantPartitions[fixture.tenantOpsKeepPartition]).toBe(true)
      expect(stateAfter.tenantPartitions[fixture.tenantAccessOldPartition]).toBe(false)
      expect(stateAfter.tenantPartitions[fixture.tenantAccessKeepPartition]).toBe(true)

      // 过期导出与超期暂存文件磁盘与 DB 已清理，用量严格下降
      expect(stateAfter.fileStatuses[fixture.expiredExportFileId]).toBe('purged')
      expect(stateAfter.fileStatuses[fixture.staleStagedFileId]).toBe('purged')
      expect(stateAfter.diskExists[fixture.expiredExportDiskPath]).toBe(false)
      expect(stateAfter.diskExists[fixture.staleStagedDiskPath]).toBe(false)
      expect(stateAfter.usedBytes).toBeLessThan(fixture.usedBytesBefore)

      // 刷新文件管理页确认页面展示用量已更新下降
      await page.getByRole('button', { name: '刷新' }).click()
      await expect(page.getByTestId('storage-used-bytes')).not.toHaveText(usedBeforeText ?? '')
    } finally {
      await ctx.close()
    }
  })

  test('场景 9：亮暗模式视觉验收与零控制台错误（覆盖任务中心、文件管理、平台与租户审计日志页）', async ({
    browser,
    fullstack,
  }) => {
    mkdirSync(SCREENSHOTS_DIR, { recursive: true })
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      await page.setViewportSize({ width: 1440, height: 900 })

      await loginWithPassword(page, seed.adminUsername, PASSWORDS.admin)
      await enterPlatformFromSelectTenant(page)
      // 登录后再挂接控制台报错监听（避免未登录态 /login 首次探测 /session/refresh 的预期 401 误报）
      const { pageErrors, consoleErrors } = trackConsoleAndPageErrors(page)

      const platformPages = [
        { path: '/platform/tasks', name: 'platform-tasks' },
        { path: '/platform/audit', name: 'platform-audit' },
      ] as const

      for (const item of platformPages) {
        await page.goto(item.path)
        await expect(page.locator('main')).toBeVisible()
        await page.screenshot({ path: resolve(SCREENSHOTS_DIR, `${item.name}-light.png`), fullPage: false })
        const overflowLight = await page.evaluate(
          () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
        )
        expect(overflowLight).toBe(false)

        await page.getByRole('button', { name: '切换至暗色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
        await page.screenshot({ path: resolve(SCREENSHOTS_DIR, `${item.name}-dark.png`), fullPage: false })
        await page.getByRole('button', { name: '切换至亮色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')
      }

      // 切入租户 Alpha 检查租户侧三页
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.alphaName) }).click()
      await expect(page.getByTestId('tenant-header-name')).toContainText(seed.alphaName)

      const tenantPages = [
        { path: '/tasks', name: 'tenant-tasks' },
        { path: '/system/files', name: 'tenant-files' },
        { path: '/system/audit', name: 'tenant-audit' },
      ] as const

      for (const item of tenantPages) {
        await page.goto(item.path)
        await expect(page.locator('main')).toBeVisible()
        await page.screenshot({ path: resolve(SCREENSHOTS_DIR, `${item.name}-light.png`), fullPage: false })
        const overflowLight = await page.evaluate(
          () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
        )
        expect(overflowLight).toBe(false)

        await page.getByRole('button', { name: '切换至暗色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
        await page.screenshot({ path: resolve(SCREENSHOTS_DIR, `${item.name}-dark.png`), fullPage: false })
        await page.getByRole('button', { name: '切换至亮色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')
      }

      expect(pageErrors).toEqual([])
      expect(consoleErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })
})
