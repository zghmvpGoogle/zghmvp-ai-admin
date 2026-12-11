import { randomBytes } from 'node:crypto'
import { mkdirSync } from 'node:fs'
import { resolve } from 'node:path'

import { expect, test as base, type Browser, type BrowserContext, type Page, type Request } from '@playwright/test'

import {
  isProcessGroupAlive,
  startFullstackEnv,
  type FullstackEnv,
  type OrgAuthGoldenSeedResult,
} from './support/fullstack-harness'
import { selectProOptionByValue } from './support/ui-helpers'

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_notifications',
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
const TENANT_ALPHA_CODE = `e2e_s5b_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_s5b_b_${RUN_TAG}`
const SCREENSHOTS_DIR = resolve(process.cwd(), 'e2e-diagnostics', 'notifications-screenshots')

// 合法 1x1 红色 PNG（供富文本内嵌图片上传实测）
const SAMPLE_PNG_BUFFER = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
  'base64',
)
const SAMPLE_TXT_BUFFER = Buffer.from('公告附件正文验证内容\n请妥善留存。\n', 'utf8')

const PASSWORDS = {
  admin: `AdminS5b!2026#${RUN_TAG}`,
  secondAdminInitial: '',
  secondAdmin: `SecAdminS5b!2026#${RUN_TAG}`,
  wangFang: `WangFangS5b!2026#${RUN_TAG}`,
  zhaoLei: `ZhaoLeiS5b!2026#${RUN_TAG}`,
  goldenR3: `GoldenR3S5b!2026#${RUN_TAG}`,
  goldenR4: `GoldenR4S5b!2026#${RUN_TAG}`,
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

function trackLatestAccessToken(page: Page): { getToken: () => string } {
  let latest = ''
  page.on('response', async (resp) => {
    const url = resp.url()
    if (
      (url.endsWith('/api/v1/session/tenant') ||
        url.endsWith('/api/v1/session/platform') ||
        url.endsWith('/api/v1/session/refresh') ||
        url.endsWith('/api/v1/auth/login') ||
        url.endsWith('/api/v1/auth/change-password')) &&
      resp.status() === 200
    ) {
      try {
        const body = (await resp.json()) as { access_token?: string }
        if (typeof body.access_token === 'string' && body.access_token) {
          latest = body.access_token
        }
      } catch {
        // ignore non-json
      }
    }
  })
  return { getToken: () => latest }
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
  await expect(page).not.toHaveURL(/\/select-tenant$/)
}

// 工作区首屏加载完成的判定：连续这么久既无在途业务请求、也无新请求发出（负载高时前端主线程处理响应可能滞后数百毫秒）
const WORKSPACE_QUIET_MS = 1_000

/**
 * 收件人“在线”的前置条件：SSE 已建连，且登录后的工作区首屏请求已全部完成（#237）。
 *
 * 只等 SSE 建连就发布强制公告时，收件人工作区可能仍在加载（顶栏任务/通知摘要、落地页列表），这些首屏请求晚于
 * 门禁生效到达服务端，会被合法地拒为 403 ANNOUNCEMENT_ACK_REQUIRED。任何客户端在得知门禁前都无法避免，
 * 这不是本组用例要验证的“在线收件人即时弹遮罩”场景，因此须在发布前等收件人工作区静止。须在登录前调用以便从首个请求开始计数。
 */
async function waitForRecipientOnline(page: Page): Promise<void> {
  let inflight = 0
  let lastActivityAt = Date.now()
  const isWorkspaceApi = (url: string) => url.includes('/api/v1/') && !url.includes('/api/v1/events/stream')
  const onStart = (req: Request) => {
    if (isWorkspaceApi(req.url())) {
      inflight += 1
      lastActivityAt = Date.now()
    }
  }
  const onEnd = (req: Request) => {
    if (isWorkspaceApi(req.url())) {
      inflight -= 1
      lastActivityAt = Date.now()
    }
  }
  page.on('request', onStart)
  page.on('requestfinished', onEnd)
  page.on('requestfailed', onEnd)
  try {
    // 从实例首次访问包含冷 Vite 编译 + 登录跳转 + SSE 建连，2-vCPU CI 需 45s 预算
    await page.waitForResponse((res) => res.url().includes('/api/v1/events/stream') && res.status() === 200, {
      timeout: 45_000,
    })
    await expect
      .poll(() => inflight === 0 && Date.now() - lastActivityAt >= WORKSPACE_QUIET_MS, {
        message: '收件人工作区首屏请求未在限时内完成',
        timeout: 30_000,
        intervals: [100],
      })
      .toBe(true)
  } finally {
    page.off('request', onStart)
    page.off('requestfinished', onEnd)
    page.off('requestfailed', onEnd)
  }
}

async function createAndPublishTenantAnnouncementViaApi(
  page: Page,
  backendURL: string,
  adminToken: string,
  input: {
    title: string
    summary: string
    bodyText: string
    level: 'urgent' | 'important' | 'banner' | 'normal' | 'silent'
    enforced: boolean
    minReadSeconds: number
    employeeIds: string[]
    extraNodes?: Array<Record<string, unknown>>
  },
): Promise<{ announcementId: string; versionId: string; versionNo: number }> {
  const createResp = await page.request.post(`${backendURL}/api/v1/tenant/announcements`, {
    headers: { Authorization: `Bearer ${adminToken}`, 'Content-Type': 'application/json' },
    data: {
      title: input.title,
      summary: input.summary,
      content: {
        type: 'doc',
        content: [
          { type: 'paragraph', content: [{ type: 'text', text: input.bodyText }] },
          ...(input.extraNodes ?? []),
        ],
      },
      level: input.level,
      enforced: input.enforced,
      min_read_seconds: input.minReadSeconds,
      targets: { all: false, departments: [], roles: [], groups: [], employees: input.employeeIds },
      pinned: true,
    },
  })
  expect(createResp.status()).toBe(200)
  const draft = (await createResp.json()) as { id: string; version: number }

  const pubResp = await page.request.post(`${backendURL}/api/v1/tenant/announcements/${draft.id}/publish`, {
    headers: { Authorization: `Bearer ${adminToken}`, 'Content-Type': 'application/json' },
    data: { expected_version: draft.version },
  })
  expect(pubResp.status()).toBe(200)
  const published = (await pubResp.json()) as {
    announcement_id: string
    version_id: string
    version_no: number
  }

  // 等待真实 Procrastinate worker 完成收件快照并置为 active
  await expect
    .poll(
      async () => {
        const detailResp = await page.request.get(`${backendURL}/api/v1/tenant/announcements/${draft.id}`, {
          headers: { Authorization: `Bearer ${adminToken}` },
        })
        if (detailResp.status() !== 200) {
          return 'error'
        }
        const detail = (await detailResp.json()) as {
          versions: Array<{ version_id: string; status: string }>
        }
        return detail.versions.find((v) => v.version_id === published.version_id)?.status ?? 'missing'
      },
      { timeout: 25_000, intervals: [150, 300, 500] },
    )
    .toBe('active')

  return {
    announcementId: published.announcement_id,
    versionId: published.version_id,
    versionNo: published.version_no,
  }
}

test.describe
  .serial('通知、安全富文本、强制公告门禁与五级提醒全栈端到端验收（双实例 uvicorn + worker + PG 18）', () => {
  test.describe.configure({ timeout: 150_000 })

  let seed!: OrgAuthGoldenSeedResult
  const secondAdminUsername = `plat_s5b_${RUN_TAG}`
  let wangFangEmpId = ''
  let zhaoLeiEmpId = ''
  let scenario1AnnouncementId = ''
  let scenario1Version1Id = ''

  test.beforeAll(async ({ browser, fullstack }) => {
    // Playwright 的 describe.configure({ timeout }) 不自动延长 beforeAll 钩子，显式放宽至 150s
    test.setTimeout(150_000)
    expect(fullstack.workerPid).not.toBeNull()
    expect(isProcessGroupAlive(fullstack.workerPid)).toBe(true)
    expect(fullstack.secondaryBackendPid).not.toBeNull()
    expect(fullstack.secondaryBackendPid).not.toBe(fullstack.backendPid)
    expect(isProcessGroupAlive(fullstack.secondaryBackendPid)).toBe(true)
    expect(fullstack.secondaryBaseURL).not.toBeNull()

    seed = await fullstack.seedOrgAuthGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })

    const secondAdmin = await fullstack.createPlatformAdmin({
      username: secondAdminUsername,
      displayName: '第二平台审批员',
      email: `${secondAdminUsername}@example.com`,
    })
    PASSWORDS.secondAdminInitial = secondAdmin.initialPassword

    // 补足 105 名员工以触发真实异步导出
    const bulkCount = await fullstack.seedOrgAuthBulkEmployees({
      tenantCode: TENANT_ALPHA_CODE,
      departmentName: '销售一部',
      count: 105,
    })
    expect(bulkCount).toBe(105)

    // 统一完成测试账号首次改密，并调低平台 export.sync_max_rows=100、查出目标员工 ID
    const setupCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await setupCtx.newPage()
      const tokenTracker = trackLatestAccessToken(page)

      const adminInit = seed.initialPasswords[seed.adminUsername]
      if (!adminInit) {
        throw new Error('缺少种子平台管理员初始密码')
      }
      await loginAndCompleteFirstPasswordChange(page, {
        username: seed.adminUsername,
        initialPassword: adminInit,
        newPassword: PASSWORDS.admin,
      })
      await enterPlatformFromSelectTenant(page)

      const platToken = tokenTracker.getToken()
      expect(platToken).not.toBe('')
      const settingsResp = await page.request.get(`${fullstack.backendURL}/api/v1/platform/settings`, {
        headers: { Authorization: `Bearer ${platToken}` },
      })
      expect(settingsResp.status()).toBe(200)
      const settingsSnap = (await settingsResp.json()) as { config_version: number }
      const putResp = await page.request.put(`${fullstack.backendURL}/api/v1/platform/settings`, {
        headers: { Authorization: `Bearer ${platToken}`, 'Content-Type': 'application/json' },
        data: {
          expected_version: settingsSnap.config_version,
          changes: [{ key: 'export.sync_max_rows', action: 'set', value: 100 }],
        },
      })
      expect(putResp.status()).toBe(200)

      // 切换进入租户甲，通过正规目标候选接口取得王芳与赵磊的员工 ID
      const enterTenantResp = await page.request.post(`${fullstack.backendURL}/api/v1/session/tenant`, {
        headers: { Authorization: `Bearer ${platToken}`, 'Content-Type': 'application/json' },
        data: { tenant_id: seed.alphaTenantId },
      })
      expect(enterTenantResp.status()).toBe(200)
      const tenantSession = (await enterTenantResp.json()) as { access_token: string }
      const wfOptsResp = await page.request.get(
        `${fullstack.backendURL}/api/v1/tenant/announcements/target-options?type=employee&keyword=${encodeURIComponent('王芳')}&limit=20`,
        { headers: { Authorization: `Bearer ${tenantSession.access_token}` } },
      )
      expect(wfOptsResp.status()).toBe(200)
      const wfOpts = (await wfOptsResp.json()) as { items: Array<{ id: string; name: string }> }
      const zlOptsResp = await page.request.get(
        `${fullstack.backendURL}/api/v1/tenant/announcements/target-options?type=employee&keyword=${encodeURIComponent('赵磊')}&limit=20`,
        { headers: { Authorization: `Bearer ${tenantSession.access_token}` } },
      )
      expect(zlOptsResp.status()).toBe(200)
      const zlOpts = (await zlOptsResp.json()) as { items: Array<{ id: string; name: string }> }
      wangFangEmpId = wfOpts.items.find((item) => item.name === '王芳')?.id ?? ''
      zhaoLeiEmpId = zlOpts.items.find((item) => item.name === '赵磊')?.id ?? ''
      expect(wangFangEmpId).not.toBe('')
      expect(zhaoLeiEmpId).not.toBe('')
    } finally {
      await setupCtx.close()
    }

    // 为收件人账号完成首次改密
    const firstPasswordList: Array<{ username: string; initialPassword: string; newPassword: string }> = [
      {
        username: secondAdminUsername,
        initialPassword: PASSWORDS.secondAdminInitial,
        newPassword: PASSWORDS.secondAdmin,
      },
      {
        username: 'wang_fang',
        initialPassword: seed.initialPasswords.wang_fang || '',
        newPassword: PASSWORDS.wangFang,
      },
      {
        username: 'zhao_lei',
        initialPassword: seed.initialPasswords.zhao_lei || '',
        newPassword: PASSWORDS.zhaoLei,
      },
      {
        username: 'golden_r3',
        initialPassword: seed.initialPasswords.golden_r3 || '',
        newPassword: PASSWORDS.goldenR3,
      },
      {
        username: 'golden_r4',
        initialPassword: seed.initialPasswords.golden_r4 || '',
        newPassword: PASSWORDS.goldenR4,
      },
    ]

    for (const acc of firstPasswordList) {
      expect(acc.initialPassword).not.toBe('')
      const ctx = await openFreshContext(browser, fullstack.baseURL)
      try {
        const page = await ctx.newPage()
        await loginAndCompleteFirstPasswordChange(page, acc)
        await expect(page).not.toHaveURL(/\/change-password$/)
      } finally {
        await ctx.close()
      }
    }
  })

  test('场景 1 & 2：发布 5 秒强制紧急公告 -> 2 名在线收件人即时弹遮罩、直调业务 API 返 403、白名单放行、提前确认返 409、满 5 秒确认成功', async ({
    browser,
    fullstack,
  }) => {
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    const wfCtx = await openFreshContext(browser, fullstack.baseURL)
    const zlCtx = await openFreshContext(browser, fullstack.baseURL)

    try {
      const adminPage = await adminCtx.newPage()
      const wfPage = await wfCtx.newPage()
      const zlPage = await zlCtx.newPage()

      const wfToken = trackLatestAccessToken(wfPage)
      const adminToken = trackLatestAccessToken(adminPage)

      // 管理员进入租户甲
      await loginWithPassword(adminPage, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(adminPage, TENANT_ALPHA_CODE)
      const adminErrors = trackConsoleAndPageErrors(adminPage)

      // 两位收件人（王芳、赵磊）保持在线并建立真实 SSE 连接
      const wfSse = waitForRecipientOnline(wfPage)
      await loginWithPassword(wfPage, 'wang_fang', PASSWORDS.wangFang)
      await wfSse
      await expect(wfPage.getByTestId('tenant-header-name')).toHaveText('黄金验收租户甲')
      const wfErrors = trackConsoleAndPageErrors(wfPage)

      const zlSse = waitForRecipientOnline(zlPage)
      await loginWithPassword(zlPage, 'zhao_lei', PASSWORDS.zhaoLei)
      await zlSse
      await expect(zlPage.getByTestId('tenant-header-name')).toHaveText('黄金验收租户甲')
      const zlErrors = trackConsoleAndPageErrors(zlPage)

      // 发布 5 秒强制紧急公告给王芳与赵磊
      const published = await createAndPublishTenantAnnouncementViaApi(
        adminPage,
        fullstack.backendURL,
        adminToken.getToken(),
        {
          title: '强制安全规范公告 v1',
          summary: '请认真阅读本条 5 秒强制紧急公告',
          bodyText: '全员须严格遵守数据导出与敏感字段保护规范。',
          level: 'urgent',
          enforced: true,
          minReadSeconds: 5,
          employeeIds: [wangFangEmpId, zhaoLeiEmpId],
        },
      )
      scenario1AnnouncementId = published.announcementId
      scenario1Version1Id = published.versionId

      // 两名在线收件人无需刷新页面即刻弹出 UrgentOverlay
      const wfOverlay = wfPage.getByTestId('urgent-overlay-dialog')
      const zlOverlay = zlPage.getByTestId('urgent-overlay-dialog')
      await expect(wfOverlay).toBeVisible({ timeout: 15_000 })
      await expect(zlOverlay).toBeVisible({ timeout: 15_000 })
      await expect(wfOverlay).toContainText('强制安全规范公告 v1')

      // Esc 与点击背景均不能关闭紧急遮罩
      await wfPage.keyboard.press('Escape')
      await expect(wfOverlay).toBeVisible()
      await expect(wfOverlay.getByTestId('urgent-overlay-confirm-btn')).toBeDisabled()

      const recipientBearer = wfToken.getToken()
      expect(recipientBearer).not.toBe('')

      // 直调非白名单业务接口均返回 403 ANNOUNCEMENT_ACK_REQUIRED
      for (const blockedReq of [
        () =>
          wfPage.request.get(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
            headers: { Authorization: `Bearer ${recipientBearer}` },
          }),
        () =>
          wfPage.request.post(`${fullstack.backendURL}/api/v1/tenant/users/exports`, {
            headers: { Authorization: `Bearer ${recipientBearer}`, 'Content-Type': 'application/json' },
            data: { scope: 'current_page', query: {} },
          }),
        () =>
          wfPage.request.get(`${fullstack.backendURL}/api/v1/me/notifications`, {
            headers: { Authorization: `Bearer ${recipientBearer}` },
          }),
        () =>
          wfPage.request.get(`${fullstack.backendURL}/api/v1/me/tasks`, {
            headers: { Authorization: `Bearer ${recipientBearer}` },
          }),
      ]) {
        const resp = await blockedReq()
        expect(resp.status()).toBe(403)
        const body = (await resp.json()) as { code: string }
        expect(body.code).toBe('ANNOUNCEMENT_ACK_REQUIRED')
      }

      // 白名单接口（me / pending / detail / view）全部放行 200
      const meResp = await wfPage.request.get(`${fullstack.backendURL}/api/v1/session/me`, {
        headers: { Authorization: `Bearer ${recipientBearer}` },
      })
      expect(meResp.status()).toBe(200)

      const pendingResp = await wfPage.request.get(`${fullstack.backendURL}/api/v1/me/announcements/pending`, {
        headers: { Authorization: `Bearer ${recipientBearer}` },
      })
      expect(pendingResp.status()).toBe(200)

      const detailResp = await wfPage.request.get(
        `${fullstack.backendURL}/api/v1/me/announcements/tenant/${published.versionId}`,
        { headers: { Authorization: `Bearer ${recipientBearer}` } },
      )
      expect(detailResp.status()).toBe(200)

      const viewResp = await wfPage.request.post(
        `${fullstack.backendURL}/api/v1/me/announcements/tenant/${published.versionId}/view`,
        { headers: { Authorization: `Bearer ${recipientBearer}` } },
      )
      expect(viewResp.status()).toBe(200)

      // 场景 2：篡改倒计时提前直调 ack -> 返回 409 ANNOUNCEMENT_MIN_READ_NOT_MET
      const prematureAck = await wfPage.request.post(
        `${fullstack.backendURL}/api/v1/me/announcements/tenant/${published.versionId}/ack`,
        { headers: { Authorization: `Bearer ${recipientBearer}` } },
      )
      expect(prematureAck.status()).toBe(409)
      const prematureBody = (await prematureAck.json()) as {
        code: string
        detail?: { reason?: string; remaining_seconds?: number }
      }
      expect(prematureBody.code).toBe('ANNOUNCEMENT_MIN_READ_NOT_MET')
      expect(prematureBody.detail?.reason).toBe('too_early')

      // 等待 5 秒倒计时结束后，王芳与赵磊在前端点击“我已阅读”确认成功
      const wfConfirmBtn = wfOverlay.getByTestId('urgent-overlay-confirm-btn')
      await expect(wfConfirmBtn).toBeEnabled({ timeout: 10_000 })
      await wfConfirmBtn.click()
      await expect(wfOverlay).toBeHidden({ timeout: 10_000 })

      const zlConfirmBtn = zlOverlay.getByTestId('urgent-overlay-confirm-btn')
      await expect(zlConfirmBtn).toBeEnabled({ timeout: 10_000 })
      await zlConfirmBtn.click()
      await expect(zlOverlay).toBeHidden({ timeout: 10_000 })

      // 确认后业务接口立即恢复 200
      const recoveredResp = await wfPage.request.get(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${recipientBearer}` },
      })
      expect(recoveredResp.status()).toBe(200)

      expect(adminErrors.pageErrors).toEqual([])
      expect(adminErrors.consoleErrors).toEqual([])
      expect(wfErrors.pageErrors).toEqual([])
      expect(wfErrors.consoleErrors).toEqual([])
      expect(zlErrors.pageErrors).toEqual([])
      expect(zlErrors.consoleErrors).toEqual([])
    } finally {
      await adminCtx.close()
      await wfCtx.close()
      await zlCtx.close()
    }
  })

  test('场景 3 & 4：双实例跨上下文同步确认解遮罩 + 撤回公告即时解未确认遮罩并保留历史确认统计', async ({
    browser,
    fullstack,
  }) => {
    const secondaryBaseURL = fullstack.secondaryBaseURL
    const secondaryBackendURL = fullstack.secondaryBackendURL
    expect(secondaryBaseURL).not.toBeNull()
    expect(secondaryBackendURL).not.toBeNull()
    if (!secondaryBaseURL || !secondaryBackendURL) {
      return
    }

    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    const wfCtxA = await openFreshContext(browser, fullstack.baseURL)
    const wfCtxB = await openFreshContext(browser, secondaryBaseURL)
    const zlCtx = await openFreshContext(browser, secondaryBaseURL)

    try {
      const adminPage = await adminCtx.newPage()
      const wfPageA = await wfCtxA.newPage()
      const wfPageB = await wfCtxB.newPage()
      const zlPage = await zlCtx.newPage()

      const adminToken = trackLatestAccessToken(adminPage)
      const wfTokenB = trackLatestAccessToken(wfPageB)
      const zlToken = trackLatestAccessToken(zlPage)

      await loginWithPassword(adminPage, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(adminPage, TENANT_ALPHA_CODE)

      // 王芳分别登录主实例（A）与从实例（B），赵磊登录从实例
      const sseA = waitForRecipientOnline(wfPageA)
      await loginWithPassword(wfPageA, 'wang_fang', PASSWORDS.wangFang)
      await sseA

      const sseB = waitForRecipientOnline(wfPageB)
      await loginWithPassword(wfPageB, 'wang_fang', PASSWORDS.wangFang)
      await sseB
      const wfErrorsB = trackConsoleAndPageErrors(wfPageB)

      const sseZl = waitForRecipientOnline(zlPage)
      await loginWithPassword(zlPage, 'zhao_lei', PASSWORDS.zhaoLei)
      await sseZl
      const zlErrors = trackConsoleAndPageErrors(zlPage)

      // 发布第二条 5 秒强制紧急公告（目标：王芳 + 赵磊）
      const secondAnn = await createAndPublishTenantAnnouncementViaApi(
        adminPage,
        fullstack.backendURL,
        adminToken.getToken(),
        {
          title: '跨实例与撤回验证强制公告',
          summary: '用于验证双实例同步确认与管理员撤回即时解除',
          bodyText: '跨实例同步确认及撤回保留历史记录验证正文。',
          level: 'urgent',
          enforced: true,
          minReadSeconds: 5,
          employeeIds: [wangFangEmpId, zhaoLeiEmpId],
        },
      )

      await expect(wfPageA.getByTestId('urgent-overlay-dialog')).toBeVisible({ timeout: 15_000 })
      await expect(wfPageB.getByTestId('urgent-overlay-dialog')).toBeVisible({ timeout: 15_000 })
      await expect(zlPage.getByTestId('urgent-overlay-dialog')).toBeVisible({ timeout: 15_000 })

      // 场景 3：王芳在主实例 Context A 满 5 秒点击确认 -> 从实例 Context B 遮罩经 SSE 即时消失且业务 API 恢复
      const confirmBtnA = wfPageA.getByTestId('urgent-overlay-confirm-btn')
      await expect(confirmBtnA).toBeEnabled({ timeout: 10_000 })
      await confirmBtnA.click()
      await expect(wfPageA.getByTestId('urgent-overlay-dialog')).toBeHidden({ timeout: 10_000 })
      await expect(wfPageB.getByTestId('urgent-overlay-dialog')).toBeHidden({ timeout: 10_000 })

      const ctxBUsersResp = await wfPageB.request.get(`${secondaryBackendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${wfTokenB.getToken()}` },
      })
      expect(ctxBUsersResp.status()).toBe(200)

      // 场景 4：赵磊尚未确认，管理员在 UI 打开公告列表填写撤回原因并撤回
      await adminPage.goto('/system/announcements')
      await expect(adminPage.getByText('跨实例与撤回验证强制公告')).toBeVisible()
      const targetRow = adminPage.locator('tr', { hasText: '跨实例与撤回验证强制公告' })
      await targetRow.getByRole('button', { name: '撤回', exact: true }).click()

      const revokeDialog = adminPage.getByRole('dialog')
      await expect(revokeDialog).toBeVisible()
      await expect(revokeDialog.getByRole('button', { name: '确认撤回' })).toBeDisabled()
      await revokeDialog.getByLabel('撤回原因').fill('演练完成提前撤回')
      await revokeDialog.getByRole('button', { name: '确认撤回' }).click()
      await expect(adminPage.getByText(/已撤回公告「跨实例与撤回验证强制公告」/)).toBeVisible()

      // 赵磊端遮罩经 SSE 即时消失，业务 API 立即恢复
      await expect(zlPage.getByTestId('urgent-overlay-dialog')).toBeHidden({ timeout: 10_000 })
      const zlUsersResp = await zlPage.request.get(`${secondaryBackendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${zlToken.getToken()}` },
      })
      expect(zlUsersResp.status()).toBe(200)

      // 统计页保留王芳的已确认记录（1 人已确认）
      await adminPage.goto(`/system/announcements/${secondAnn.announcementId}/stats`)
      await expect(adminPage.getByTestId('announcement-stats-kpis')).toContainText('1')
      await expect(adminPage.locator('tr', { hasText: '王芳' })).not.toContainText('未确认')

      expect(wfErrorsB.pageErrors).toEqual([])
      expect(wfErrorsB.consoleErrors).toEqual([])
      expect(zlErrors.pageErrors).toEqual([])
      expect(zlErrors.consoleErrors).toEqual([])
    } finally {
      await adminCtx.close()
      await wfCtxA.close()
      await wfCtxB.close()
      await zlCtx.close()
    }
  })

  test('场景 5：发布修订版 v2 -> 已确认收件人重新被强制拦截并重新确认；统计页在 v1/v2 间切换并导出带水印名单', async ({
    browser,
    fullstack,
  }) => {
    expect(scenario1AnnouncementId).not.toBe('')
    expect(scenario1Version1Id).not.toBe('')

    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    const wfCtx = await openFreshContext(browser, fullstack.baseURL)
    const zlCtx = await openFreshContext(browser, fullstack.baseURL)

    try {
      const adminPage = await adminCtx.newPage()
      const wfPage = await wfCtx.newPage()
      const zlPage = await zlCtx.newPage()

      const wfToken = trackLatestAccessToken(wfPage)

      await loginWithPassword(adminPage, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(adminPage, TENANT_ALPHA_CODE)
      const adminErrors = trackConsoleAndPageErrors(adminPage)

      const wfSse = waitForRecipientOnline(wfPage)
      await loginWithPassword(wfPage, 'wang_fang', PASSWORDS.wangFang)
      await wfSse
      const wfErrors = trackConsoleAndPageErrors(wfPage)

      const zlSse = waitForRecipientOnline(zlPage)
      await loginWithPassword(zlPage, 'zhao_lei', PASSWORDS.zhaoLei)
      await zlSse

      // 管理员在编辑器中修改场景 1 公告并发布修订版 v2
      await adminPage.goto(`/system/announcements/${scenario1AnnouncementId}`)
      const titleInput = adminPage.getByLabel('公告标题')
      await expect(titleInput).toHaveValue('强制安全规范公告 v1')
      await titleInput.fill('强制安全规范公告 v2（修订版）')

      await adminPage.getByRole('button', { name: '发布修订版' }).click()
      const publishDialog = adminPage.getByRole('dialog')
      await expect(publishDialog).toBeVisible()
      await expect(publishDialog.getByTestId('publish-estimated-count')).toContainText('2 人')
      await expect(publishDialog).toContainText('全部收件人需重新确认')
      await publishDialog.getByRole('button', { name: '确认发布修订版' }).click()
      await expect(adminPage.getByText(/公告 v2 已提交发布/)).toBeVisible()

      // 曾确认过 v1 的王芳再次被强制拦截
      const wfOverlay = wfPage.getByTestId('urgent-overlay-dialog')
      await expect(wfOverlay).toBeVisible({ timeout: 20_000 })
      await expect(wfOverlay).toContainText('强制安全规范公告 v2（修订版）')
      await expect(wfOverlay).toContainText('v2')

      const blockedAgain = await wfPage.request.get(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${wfToken.getToken()}` },
      })
      expect(blockedAgain.status()).toBe(403)
      expect(((await blockedAgain.json()) as { code: string }).code).toBe('ANNOUNCEMENT_ACK_REQUIRED')

      // 王芳与赵磊满 5 秒后重新确认 v2
      const wfConfirmBtn = wfOverlay.getByTestId('urgent-overlay-confirm-btn')
      await expect(wfConfirmBtn).toBeEnabled({ timeout: 10_000 })
      await wfConfirmBtn.click()
      await expect(wfOverlay).toBeHidden({ timeout: 10_000 })

      const zlOverlay = zlPage.getByTestId('urgent-overlay-dialog')
      await expect(zlOverlay).toBeVisible({ timeout: 15_000 })
      const zlConfirmBtn = zlOverlay.getByTestId('urgent-overlay-confirm-btn')
      await expect(zlConfirmBtn).toBeEnabled({ timeout: 10_000 })
      await zlConfirmBtn.click()
      await expect(zlOverlay).toBeHidden({ timeout: 10_000 })

      // 统计页校验 v2 与 v1 切换，并校验带水印名单导出
      await adminPage.goto(`/system/announcements/${scenario1AnnouncementId}/stats`)
      const versionSelect = adminPage.getByRole('button', { name: /切换公告发布版本/ })
      await expect(versionSelect).toBeVisible()
      await expect(adminPage.getByTestId('announcement-stats-kpis')).toContainText('100.0%')

      // 切到 v1（已被替代）
      await selectProOptionByValue(adminPage, versionSelect, scenario1Version1Id)
      await expect(adminPage.getByText('已被替代').first()).toBeVisible()
      await expect(adminPage.getByTestId('announcement-stats-kpis')).toContainText('2')

      // 导出带水印 .xlsx 名单并验水印
      await adminPage.getByRole('button', { name: '导出阅读名单' }).click()
      const exportDialog = adminPage.getByRole('alertdialog')
      await expect(exportDialog).toContainText('导出将记入审计并加水印')
      const downloadPromise = adminPage.waitForEvent('download')
      await exportDialog.getByRole('button', { name: '确认导出' }).click()
      const download = await downloadPromise
      const downloadPath = await download.path()
      expect(downloadPath).not.toBeNull()
      if (downloadPath) {
        const watermark = await fullstack.inspectXlsxWatermark(downloadPath)
        expect(watermark.rowCount).toBeGreaterThanOrEqual(2)
        expect(watermark.headerText || watermark.footerText).toBeTruthy()
      }

      expect(adminErrors.pageErrors).toEqual([])
      expect(adminErrors.consoleErrors).toEqual([])
      expect(wfErrors.pageErrors).toEqual([])
      expect(wfErrors.consoleErrors).toEqual([])
    } finally {
      await adminCtx.close()
      await wfCtx.close()
      await zlCtx.close()
    }
  })

  test('场景 6：强制公告前发起的在途异步导出在 worker 正常完成；确认前下载返 403、确认后下载成功且收到完成通知', async ({
    browser,
    fullstack,
  }) => {
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    const wfCtx = await openFreshContext(browser, fullstack.baseURL)

    try {
      const adminPage = await adminCtx.newPage()
      const wfPage = await wfCtx.newPage()

      const adminToken = trackLatestAccessToken(adminPage)
      const wfToken = trackLatestAccessToken(wfPage)

      await loginWithPassword(adminPage, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(adminPage, TENANT_ALPHA_CODE)

      const wfSse = waitForRecipientOnline(wfPage)
      await loginWithPassword(wfPage, 'wang_fang', PASSWORDS.wangFang)
      await wfSse
      const wfErrors = trackConsoleAndPageErrors(wfPage)

      // 导出与发布期间收件人页面离线（#237）：worker 并发执行导出与发布，导出的 task.updated 可能在门禁生效提交前送达，
      // 页面据此发出的补拉若晚于提交到达服务端会被合法拒为 403（浏览器必记一条控制台错误，任何客户端都无法避免）。
      // 在线收件人对事件的即时反应由场景 1-5 与 Vitest AnnouncementGateEventOrdering 确定性覆盖；本场景只验证在途任务本身。
      await wfPage.goto('about:blank')

      // 预先创建 5 秒强制紧急公告草稿，随后在发起异步导出后立即发布，模拟在途任务与强制门禁并发
      const draftResp = await adminPage.request.post(`${fullstack.backendURL}/api/v1/tenant/announcements`, {
        headers: { Authorization: `Bearer ${adminToken.getToken()}`, 'Content-Type': 'application/json' },
        data: {
          title: '在途导出拦截验证强制公告',
          summary: '验证在途任务继续完成但确认前不可下载产物',
          content: {
            type: 'doc',
            content: [
              {
                type: 'paragraph',
                content: [{ type: 'text', text: '强制公告生效期间已入队任务继续完成，确认后即可下载。' }],
              },
            ],
          },
          level: 'urgent',
          enforced: true,
          min_read_seconds: 5,
          targets: { all: false, departments: [], roles: [], groups: [], employees: [wangFangEmpId] },
          pinned: true,
        },
      })
      expect(draftResp.status()).toBe(200)
      const draft = (await draftResp.json()) as { id: string; version: number }

      // 王芳发起异步员工导出（105+ 行 > sync_max_rows=100）
      const exportResp = await wfPage.request.post(`${fullstack.backendURL}/api/v1/tenant/users/exports`, {
        headers: { Authorization: `Bearer ${wfToken.getToken()}`, 'Content-Type': 'application/json' },
        data: { scope: 'all_filtered', query: {} },
      })
      expect([200, 202]).toContain(exportResp.status())
      const exportJob = (await exportResp.json()) as { export_id: string; status: string }
      expect(exportJob.export_id).toBeTruthy()

      // 立即发布 5 秒强制紧急公告给王芳
      const publishResp = await adminPage.request.post(
        `${fullstack.backendURL}/api/v1/tenant/announcements/${draft.id}/publish`,
        {
          headers: { Authorization: `Bearer ${adminToken.getToken()}`, 'Content-Type': 'application/json' },
          data: { expected_version: draft.version },
        },
      )
      expect(publishResp.status()).toBe(200)

      // 发布为异步任务：经白名单待处理公告接口确认门禁已对王芳生效
      await expect
        .poll(
          async () => {
            const pendingResp = await wfPage.request.get(`${fullstack.backendURL}/api/v1/me/announcements/pending`, {
              headers: { Authorization: `Bearer ${wfToken.getToken()}` },
            })
            if (pendingResp.status() !== 200) {
              return false
            }
            const pending = (await pendingResp.json()) as {
              urgent_pending: Array<{ announcement_id: string; enforced: boolean }>
            }
            return pending.urgent_pending.some((item) => item.enforced && item.announcement_id === draft.id)
          },
          { timeout: 30_000, intervals: [200, 400, 600] },
        )
        .toBe(true)

      // 轮询管理员侧任务列表，确认王芳的在途导出任务在强制期间仍由 worker 顺利跑到 succeeded
      await expect
        .poll(
          async () => {
            const tasksResp = await adminPage.request.get(`${fullstack.backendURL}/api/v1/tenant/tasks?page_size=20`, {
              headers: { Authorization: `Bearer ${adminToken.getToken()}` },
            })
            if (tasksResp.status() !== 200) {
              return 'error'
            }
            const data = (await tasksResp.json()) as {
              items: Array<{ subject_id: string; status: string }>
            }
            return data.items.find((t) => t.subject_id === exportJob.export_id)?.status ?? 'missing'
          },
          { timeout: 30_000, intervals: [200, 400, 600] },
        )
        .toBe('succeeded')

      // 确认前下载产物返回 403 ANNOUNCEMENT_ACK_REQUIRED
      const blockedDownload = await wfPage.request.get(
        `${fullstack.backendURL}/api/v1/tenant/users/exports/${exportJob.export_id}/file`,
        { headers: { Authorization: `Bearer ${wfToken.getToken()}` } },
      )
      expect(blockedDownload.status()).toBe(403)
      expect(((await blockedDownload.json()) as { code: string }).code).toBe('ANNOUNCEMENT_ACK_REQUIRED')

      // 收件人重新打开应用：首屏即弹出强制公告遮罩
      await wfPage.goto('/')
      const wfOverlay = wfPage.getByTestId('urgent-overlay-dialog')
      await expect(wfOverlay).toBeVisible({ timeout: 15_000 })

      // 满 5 秒后确认强制公告
      const confirmBtn = wfOverlay.getByTestId('urgent-overlay-confirm-btn')
      await expect(confirmBtn).toBeEnabled({ timeout: 10_000 })
      await confirmBtn.click()
      await expect(wfOverlay).toBeHidden({ timeout: 10_000 })

      // 确认后下载导出产物成功 200
      const okDownload = await wfPage.request.get(
        `${fullstack.backendURL}/api/v1/tenant/users/exports/${exportJob.export_id}/file`,
        { headers: { Authorization: `Bearer ${wfToken.getToken()}` } },
      )
      expect(okDownload.status()).toBe(200)
      const binary = await okDownload.body()
      expect(binary.byteLength).toBeGreaterThan(200)

      // 顶栏铃铛展示未读数，且消息中心收到导出完成通知并可全部标为已读
      await expect(wfPage.getByTestId('notification-bell-badge')).toBeVisible({ timeout: 10_000 })
      await wfPage.goto('/messages')
      await expect(wfPage.getByText(/任务已完成/).first()).toBeVisible({ timeout: 10_000 })
      await wfPage.getByRole('button', { name: '全部标为已读' }).click()
      await expect(wfPage.getByText(/已将 \d+ 条未读通知标为已读/)).toBeVisible()

      expect(wfErrors.pageErrors).toEqual([])
      expect(wfErrors.consoleErrors).toEqual([])
    } finally {
      await adminCtx.close()
      await wfCtx.close()
    }
  })

  test('场景 7：富文本含内嵌图片与附件发布 -> 收件人 blob 正常渲染与下载、非收件人直访返 404 NOT_FOUND', async ({
    browser,
    fullstack,
  }) => {
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    const wfCtx = await openFreshContext(browser, fullstack.baseURL)
    const r3Ctx = await openFreshContext(browser, fullstack.baseURL)

    try {
      const adminPage = await adminCtx.newPage()
      const wfPage = await wfCtx.newPage()
      const r3Page = await r3Ctx.newPage()

      const adminToken = trackLatestAccessToken(adminPage)
      const r3Token = trackLatestAccessToken(r3Page)

      await loginWithPassword(adminPage, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(adminPage, TENANT_ALPHA_CODE)

      // 通过真实暂存接口上传内嵌图片与附件
      const imgUpload = await adminPage.request.post(`${fullstack.backendURL}/api/v1/tenant/announcements/assets`, {
        headers: { Authorization: `Bearer ${adminToken.getToken()}` },
        multipart: {
          purpose: 'inline_image',
          file: { name: 'topology.png', mimeType: 'image/png', buffer: SAMPLE_PNG_BUFFER },
        },
      })
      expect(imgUpload.status()).toBe(200)
      const uploadedImg = (await imgUpload.json()) as { file_id: string }

      const attUpload = await adminPage.request.post(`${fullstack.backendURL}/api/v1/tenant/announcements/assets`, {
        headers: { Authorization: `Bearer ${adminToken.getToken()}` },
        multipart: {
          purpose: 'attachment',
          file: { name: '操作说明.txt', mimeType: 'text/plain', buffer: SAMPLE_TXT_BUFFER },
        },
      })
      expect(attUpload.status()).toBe(200)
      const uploadedAtt = (await attUpload.json()) as { file_id: string }

      // 发布给王芳（不含 golden_r3）
      const mediaAnn = await createAndPublishTenantAnnouncementViaApi(
        adminPage,
        fullstack.backendURL,
        adminToken.getToken(),
        {
          title: '含配图与附件的富文本公告',
          summary: '请查收下方配图及附件操作说明',
          bodyText: '本公告包含系统内嵌配图与附件文件：',
          level: 'normal',
          enforced: false,
          minReadSeconds: 0,
          employeeIds: [wangFangEmpId],
          extraNodes: [
            { type: 'image', attrs: { fileId: uploadedImg.file_id, alt: '系统架构示意' } },
            { type: 'fileAttachment', attrs: { fileId: uploadedAtt.file_id, name: '操作说明.txt' } },
          ],
        },
      )

      // 收件人王芳从消息中心公告页签点进阅读页
      await loginWithPassword(wfPage, 'wang_fang', PASSWORDS.wangFang)
      await expect(wfPage.getByTestId('tenant-header-name')).toBeVisible()
      const wfErrors = trackConsoleAndPageErrors(wfPage)
      await wfPage.goto('/messages?tab=announcements')
      await wfPage.getByRole('button', { name: '含配图与附件的富文本公告' }).click()
      await expect(wfPage).toHaveURL(new RegExp(`/announcements/tenant/${mediaAnn.versionId}$`))

      // 图片以 blob: URL 正常加载且 naturalWidth > 0
      const renderedImg = wfPage.getByRole('img', { name: '系统架构示意' })
      await expect(renderedImg).toBeVisible({ timeout: 10_000 })
      await expect
        .poll(async () => renderedImg.evaluate((el: HTMLImageElement) => ({ src: el.src, width: el.naturalWidth })))
        .toEqual({ src: expect.stringMatching(/^blob:/), width: 1 })

      // 附件可下载
      const attDownloadPromise = wfPage.waitForEvent('download')
      await wfPage.getByRole('button', { name: '下载附件：操作说明.txt' }).click()
      const attDownload = await attDownloadPromise
      expect(attDownload.suggestedFilename()).toContain('操作说明')

      // 非收件人 golden_r3 直访公告与素材均返回 404 NOT_FOUND
      await loginWithPassword(r3Page, 'golden_r3', PASSWORDS.goldenR3)
      await expect(r3Page.getByTestId('tenant-header-name')).toBeVisible()
      const nonRecipientDetail = await r3Page.request.get(
        `${fullstack.backendURL}/api/v1/me/announcements/tenant/${mediaAnn.versionId}`,
        { headers: { Authorization: `Bearer ${r3Token.getToken()}` } },
      )
      expect(nonRecipientDetail.status()).toBe(404)
      expect(((await nonRecipientDetail.json()) as { code: string }).code).toBe('NOT_FOUND')

      const nonRecipientAsset = await r3Page.request.get(
        `${fullstack.backendURL}/api/v1/me/announcements/tenant/${mediaAnn.versionId}/assets/${uploadedImg.file_id}`,
        { headers: { Authorization: `Bearer ${r3Token.getToken()}` } },
      )
      expect(nonRecipientAsset.status()).toBe(404)
      expect(((await nonRecipientAsset.json()) as { code: string }).code).toBe('NOT_FOUND')

      expect(wfErrors.pageErrors).toEqual([])
      expect(wfErrors.consoleErrors).toEqual([])
    } finally {
      await adminCtx.close()
      await wfCtx.close()
      await r3Ctx.close()
    }
  })

  test('场景 8：平台指定租户公告投递 + 高危审批发起/决断通知直达抽屉 + 通知偏好切换 + 亮暗模式截图无报错', async ({
    browser,
    fullstack,
  }) => {
    const plat1Ctx = await openFreshContext(browser, fullstack.baseURL)
    const plat2Ctx = await openFreshContext(browser, fullstack.baseURL)
    const betaUserCtx = await openFreshContext(browser, fullstack.baseURL)
    const wfCtx = await openFreshContext(browser, fullstack.baseURL)

    try {
      const plat1Page = await plat1Ctx.newPage()
      const plat2Page = await plat2Ctx.newPage()
      const betaPage = await betaUserCtx.newPage()
      const wfPage = await wfCtx.newPage()

      const plat1Token = trackLatestAccessToken(plat1Page)

      // 1) 平台管理员 1 发布定向发给租户乙（beta）的平台公告
      await loginWithPassword(plat1Page, seed.adminUsername, PASSWORDS.admin)
      await enterPlatformFromSelectTenant(plat1Page)
      const plat1Errors = trackConsoleAndPageErrors(plat1Page)

      const platDraftResp = await plat1Page.request.post(`${fullstack.backendURL}/api/v1/platform/announcements`, {
        headers: { Authorization: `Bearer ${plat1Token.getToken()}`, 'Content-Type': 'application/json' },
        data: {
          title: '仅面向租户乙的平台维护公告',
          summary: '租户乙专属平台升级通知',
          content: {
            type: 'doc',
            content: [{ type: 'paragraph', content: [{ type: 'text', text: '仅租户乙成员可见本平台公告。' }] }],
          },
          level: 'normal',
          enforced: false,
          min_read_seconds: 0,
          targets: { all_tenants: false, tenant_ids: [seed.betaTenantId] },
          pinned: false,
        },
      })
      expect(platDraftResp.status()).toBe(200)
      const platDraft = (await platDraftResp.json()) as { id: string; version: number }

      const platPubResp = await plat1Page.request.post(
        `${fullstack.backendURL}/api/v1/platform/announcements/${platDraft.id}/publish`,
        {
          headers: { Authorization: `Bearer ${plat1Token.getToken()}`, 'Content-Type': 'application/json' },
          data: { expected_version: platDraft.version },
        },
      )
      expect(platPubResp.status()).toBe(200)
      const platPub = (await platPubResp.json()) as { version_id: string }

      await expect
        .poll(
          async () => {
            const detailResp = await plat1Page.request.get(
              `${fullstack.backendURL}/api/v1/platform/announcements/${platDraft.id}`,
              { headers: { Authorization: `Bearer ${plat1Token.getToken()}` } },
            )
            const detail = (await detailResp.json()) as {
              versions: Array<{ version_id: string; status: string }>
            }
            return detail.versions.find((v) => v.version_id === platPub.version_id)?.status ?? 'missing'
          },
          { timeout: 25_000, intervals: [150, 300, 500] },
        )
        .toBe('active')

      // 租户乙成员 golden_r4 可在消息中心看到“平台公告”，租户甲成员 wang_fang 看不到
      await loginWithPassword(betaPage, 'golden_r4', PASSWORDS.goldenR4)
      await expect(betaPage.getByTestId('tenant-header-name')).toBeVisible()
      const betaErrors = trackConsoleAndPageErrors(betaPage)
      await betaPage.goto('/messages?tab=announcements')
      await expect(betaPage.getByRole('button', { name: '仅面向租户乙的平台维护公告' })).toBeVisible({
        timeout: 10_000,
      })

      await loginWithPassword(wfPage, 'wang_fang', PASSWORDS.wangFang)
      await expect(wfPage.getByTestId('tenant-header-name')).toBeVisible()
      const wfErrors = trackConsoleAndPageErrors(wfPage)
      await wfPage.goto('/messages?tab=announcements')
      await expect(wfPage.getByTestId('messages-center-page')).toBeVisible()
      await expect(wfPage.getByText('仅面向租户乙的平台维护公告')).toHaveCount(0)

      // 2) 平台高危审批发起 -> 平台管理员 2 收到 approval.pending 通知并跳转直达审批抽屉 -> 驳回 -> 平台管理员 1 收到 approval.decided 通知
      const accountsResp = await plat1Page.request.get(
        `${fullstack.backendURL}/api/v1/platform/accounts?keyword=org_only_viewer`,
        { headers: { Authorization: `Bearer ${plat1Token.getToken()}` } },
      )
      expect(accountsResp.status()).toBe(200)
      const accountsData = (await accountsResp.json()) as {
        items: Array<{ account_id: string; username: string }>
      }
      const targetAccountId = accountsData.items.find((a) => a.username === 'org_only_viewer')?.account_id ?? ''
      expect(targetAccountId).not.toBe('')

      const createApprovalResp = await plat1Page.request.post(`${fullstack.backendURL}/api/v1/platform/approvals`, {
        headers: { Authorization: `Bearer ${plat1Token.getToken()}`, 'Content-Type': 'application/json' },
        data: {
          action: 'ban_platform_account',
          target_id: targetAccountId,
          reason: '审批通知链路验收演练',
        },
      })
      expect(createApprovalResp.status()).toBe(201)
      const approval = (await createApprovalResp.json()) as { approval_id: string }

      // 平台管理员 2 登录平台，收到待审批重要弹窗（approval.pending）并点击查看详情直达审批抽屉
      await loginWithPassword(plat2Page, secondAdminUsername, PASSWORDS.secondAdmin)
      await expect(plat2Page).toHaveURL(/\/platform\//)
      const plat2Errors = trackConsoleAndPageErrors(plat2Page)
      const importantDialog = plat2Page.getByTestId('important-reminder-dialog')
      await expect(importantDialog).toBeVisible({ timeout: 10_000 })
      await expect(importantDialog).toContainText(/待复核高危审批/)
      await importantDialog.getByRole('button', { name: '查看详情' }).click()
      await expect(plat2Page).toHaveURL(new RegExp(`/platform/approvals\\?approval_id=${approval.approval_id}`))

      // 在审批抽屉内驳回该申请
      const rejectBtn = plat2Page.getByRole('button', { name: '驳回', exact: true })
      await expect(rejectBtn).toBeVisible({ timeout: 10_000 })
      await rejectBtn.click()
      await plat2Page.getByPlaceholder('可填写复核意见（最多 200 字）').fill('演练测试驳回')
      await plat2Page.getByRole('button', { name: '确认驳回' }).click()
      await expect(plat2Page.getByText('已驳回该高危审批单')).toBeVisible({ timeout: 10_000 })

      // 平台管理员 1 在平台消息中心收到审批结果通知并跳转直达该审批单
      await plat1Page.goto('/platform/messages')
      const decidedRow = plat1Page.locator('tr', { hasText: /高危审批已拒绝/ }).first()
      await expect(decidedRow).toBeVisible({ timeout: 10_000 })
      await decidedRow.getByRole('button', { name: '查看详情' }).click()
      await expect(plat1Page).toHaveURL(new RegExp(`/platform/approvals\\?approval_id=${approval.approval_id}`))

      // 3) 个人中心通知偏好卡片切换 normal 开关
      await wfPage.goto('/profile')
      const prefCard = wfPage.getByTestId('profile-notification-preferences-card')
      await expect(prefCard).toBeVisible()
      const normalSwitch = prefCard.getByRole('switch', { name: '开关普通站内通知' })
      const normalSwitchBtn = prefCard.getByTestId('notification-pref-switch-normal')
      await expect(normalSwitch).toBeChecked()
      await normalSwitchBtn.click()
      await expect(prefCard.getByText('普通站内通知已关闭')).toBeVisible()
      await expect(normalSwitch).not.toBeChecked()
      await normalSwitchBtn.click()
      await expect(prefCard.getByText('普通站内通知已开启')).toBeVisible()
      await expect(normalSwitch).toBeChecked()

      // 4) 亮暗模式截图验收（消息中心、公告列表、新建公告富文本编辑器）
      mkdirSync(SCREENSHOTS_DIR, { recursive: true })
      await wfPage.goto('/messages')
      await expect(wfPage.getByTestId('messages-center-page')).toBeVisible()
      await expect(wfPage.getByText('正在加载站内通知…')).toHaveCount(0)
      await wfPage.screenshot({ path: resolve(SCREENSHOTS_DIR, 'messages-light.png'), fullPage: true })
      await wfPage.getByRole('button', { name: '切换至暗色模式' }).click()
      await expect(wfPage.getByRole('button', { name: '切换至亮色模式' })).toBeVisible()
      await wfPage.screenshot({ path: resolve(SCREENSHOTS_DIR, 'messages-dark.png'), fullPage: true })

      await plat1Page.goto('/platform/announcements')
      await expect(plat1Page.getByTestId('announcements-list-page')).toBeVisible()
      await expect(plat1Page.getByText('正在加载公告列表…')).toHaveCount(0)
      await plat1Page.screenshot({ path: resolve(SCREENSHOTS_DIR, 'announcements-list-light.png'), fullPage: true })
      await plat1Page.goto('/platform/announcements/new')
      await expect(plat1Page.getByTestId('announcement-editor-page')).toBeVisible()
      await plat1Page.screenshot({ path: resolve(SCREENSHOTS_DIR, 'announcement-editor-light.png'), fullPage: true })
      await plat1Page.getByRole('button', { name: '切换至暗色模式' }).click()
      await expect(plat1Page.getByRole('button', { name: '切换至亮色模式' })).toBeVisible()
      await plat1Page.screenshot({ path: resolve(SCREENSHOTS_DIR, 'announcement-editor-dark.png'), fullPage: true })

      expect(plat1Errors.pageErrors).toEqual([])
      expect(plat1Errors.consoleErrors).toEqual([])
      expect(plat2Errors.pageErrors).toEqual([])
      expect(plat2Errors.consoleErrors).toEqual([])
      expect(betaErrors.pageErrors).toEqual([])
      expect(betaErrors.consoleErrors).toEqual([])
      expect(wfErrors.pageErrors).toEqual([])
      expect(wfErrors.consoleErrors).toEqual([])
    } finally {
      await plat1Ctx.close()
      await plat2Ctx.close()
      await betaUserCtx.close()
      await wfCtx.close()
    }
  })
})
