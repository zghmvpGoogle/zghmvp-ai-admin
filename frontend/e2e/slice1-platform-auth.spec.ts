import { expect, test as base, type Browser, type BrowserContext, type Page, type Response } from '@playwright/test'

import { startFullstackEnv, type FullstackEnv } from './support/fullstack-harness'

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_slice1' })
      try {
        await provide(env)
      } finally {
        await env.stop()
      }
    },
    { scope: 'worker', timeout: 90_000 },
  ],
})

const PRIMARY_ADMIN = {
  username: 'e2e_admin',
  displayName: '首管验收账号',
  email: 'e2e_admin@example.com',
} as const

const LOCKOUT_ADMIN = {
  username: 'e2e_lockout',
  displayName: '锁定测试账号',
  email: 'e2e_lockout@example.com',
} as const

const FIRST_NEW_PASSWORD = 'FirstPass!2026#A'
const SECOND_NEW_PASSWORD = 'SecondPass!2026#B'
const WRONG_PASSWORD = 'WrongPass!2026#Z'

function trackPageErrors(page: Page): string[] {
  const errors: string[] = []
  page.on('pageerror', (error) => {
    errors.push(error.message)
  })
  return errors
}

async function openFreshContext(browser: Browser, baseURL: string): Promise<BrowserContext> {
  return browser.newContext({
    baseURL,
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
  })
}

async function readErrorCode(response: Response): Promise<{ code: string; detail?: Record<string, unknown> | null }> {
  const body: unknown = await response.json()
  if (typeof body !== 'object' || body === null || !('code' in body) || typeof body.code !== 'string') {
    throw new Error(`接口错误响应缺少合法 code 字段：${JSON.stringify(body)}`)
  }
  const detail =
    'detail' in body && typeof body.detail === 'object' ? (body.detail as Record<string, unknown> | null) : undefined
  return { code: body.code, detail }
}

function readJwtIssuedAtSecond(token: string): number {
  const payloadSegment = token.split('.')[1]
  if (!payloadSegment) {
    throw new Error('无法解析访问令牌载荷段')
  }
  const decoded: unknown = JSON.parse(Buffer.from(payloadSegment, 'base64url').toString('utf8'))
  if (typeof decoded !== 'object' || decoded === null || !('iat' in decoded) || typeof decoded.iat !== 'number') {
    throw new Error('访问令牌载荷缺少数值型 iat 字段')
  }
  return decoded.iat
}

async function readAccessTokenFromRefreshResponse(response: Response): Promise<string> {
  const body: unknown = await response.json()
  if (typeof body !== 'object' || body === null || !('access_token' in body) || typeof body.access_token !== 'string') {
    throw new Error(`刷新接口响应缺少 access_token：${JSON.stringify(body)}`)
  }
  return body.access_token
}

async function submitLoginForm(page: Page, login: string, password: string): Promise<Response> {
  await page.getByPlaceholder('请输入用户名或邮箱').fill(login)
  await page.getByPlaceholder('请输入密码').fill(password)

  const responsePromise = page.waitForResponse(
    (res) => res.url().endsWith('/api/v1/session/login') && res.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '登录' }).click()
  return responsePromise
}

async function loginIntoPlatformWorkspace(page: Page, login: string, password: string): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()

  const loginResponse = await submitLoginForm(page, login, password)
  expect(loginResponse.status()).toBe(200)

  await expect(page).toHaveURL(/\/platform\/admins(?:\?.*)?$/)
  const table = page.getByRole('grid', { name: '平台管理员列表' })
  await expect(table).toBeVisible()
  await expect(table.getByRole('row').filter({ hasText: PRIMARY_ADMIN.username })).toBeVisible()
}

test.describe.serial('业务第一切片（Slice 1）全栈端到端验收（真实后端 + PostgreSQL 18）', () => {
  test('场景 1：首次登录 → 强制改密 → 自动进入平台工作区 → 看到管理员列表', async ({ browser, fullstack }) => {
    const created = await fullstack.createPlatformAdmin(PRIMARY_ADMIN)

    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await context.newPage()
      const pageErrors = trackPageErrors(page)

      await page.goto('/login')
      await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()

      const loginResponse = await submitLoginForm(page, created.username, created.initialPassword)
      expect(loginResponse.status()).toBe(200)

      // 首次登录自动进入强制改密页
      await expect(page).toHaveURL(/\/change-password$/)
      await expect(page.getByRole('heading', { name: '首次登录修改密码' })).toBeVisible()
      await expect(page.getByText(created.displayName)).toBeVisible()
      await expect(page.getByText(created.username)).toBeVisible()

      // 完成强制改密后无需重新登录，自动进入平台管理员列表页
      await page.getByPlaceholder('请输入当前密码').fill(created.initialPassword)
      await page.getByPlaceholder('请输入新密码').fill(FIRST_NEW_PASSWORD)
      await page.getByPlaceholder('请再次输入新密码').fill(FIRST_NEW_PASSWORD)

      const changePasswordResponsePromise = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/session/password') && res.request().method() === 'POST',
      )
      const enterPlatformResponsePromise = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/session/platform') && res.request().method() === 'POST',
      )
      await page.getByRole('button', { name: '确认修改密码' }).click()

      expect((await changePasswordResponsePromise).status()).toBe(200)
      expect((await enterPlatformResponsePromise).status()).toBe(200)

      await expect(page).toHaveURL(/\/platform\/admins(?:\?.*)?$/)
      await expect(page.getByText('共 1 位管理员')).toBeVisible()

      const table = page.getByRole('grid', { name: '平台管理员列表' })
      const adminRow = table.getByRole('row').filter({ hasText: created.username })
      await expect(adminRow).toBeVisible()
      await expect(adminRow).toContainText(created.displayName)
      await expect(adminRow).toContainText(created.email)
      await expect(adminRow).toContainText('启用')

      expect(pageErrors).toEqual([])
    } finally {
      await context.close()
    }
  })

  test('场景 2：CLI 重置密码即时失效并带回登录页提示原因，再次登录被强制改密', async ({ browser, fullstack }) => {
    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await context.newPage()
      const pageErrors = trackPageErrors(page)

      let activeAccessToken = ''
      page.on('response', async (resp) => {
        if (
          (resp.url().endsWith('/api/v1/session/login') ||
            resp.url().endsWith('/api/v1/session/platform') ||
            resp.url().endsWith('/api/v1/session/refresh')) &&
          resp.status() === 200
        ) {
          try {
            const payload = (await resp.json()) as { access_token?: string }
            if (typeof payload.access_token === 'string') {
              activeAccessToken = payload.access_token
            }
          } catch {
            // ignore non-json
          }
        }
      })

      await loginIntoPlatformWorkspace(page, PRIMARY_ADMIN.username, FIRST_NEW_PASSWORD)
      expect(activeAccessToken.length).toBeGreaterThan(0)

      // 在浏览器已登录状态下执行真实服务器命令重置密码
      const resetResult = await fullstack.resetPlatformAdminPassword({
        account: PRIMARY_ADMIN.username,
        operator: 'e2e-operator',
        reason: '端到端验收测试重置密码即时失效',
      })
      expect(resetResult.username).toBe(PRIMARY_ADMIN.username)
      expect(resetResult.revokedSessionCount).toBeGreaterThanOrEqual(1)

      // SSE 会话通道即时收到 session_closed(revoked) 并自动带回登录页提示原因（无需用户额外点击）
      await expect(page).toHaveURL(/\/login$/, { timeout: 15_000 })
      await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
      const revokedAlert = page.getByRole('alert')
      await expect(revokedAlert).toContainText('会话状态提醒')
      await expect(revokedAlert).toContainText('当前会话已失效，请重新登录')

      // 同时确认旧访问令牌发往真实后端的 API 请求被严格拒绝（401 AUTH_SESSION_REVOKED）
      const revokedApiResp = await page.request.get(`${fullstack.baseURL}/api/v1/platform/admins`, {
        headers: {
          Authorization: `Bearer ${activeAccessToken}`,
          'X-Requested-With': 'fetch',
        },
      })
      expect(revokedApiResp.status()).toBe(401)
      expect(((await revokedApiResp.json()) as { code?: string }).code).toBe('AUTH_SESSION_REVOKED')

      // 使用 CLI 输出的新临时密码再次登录，被强制进入修改密码页
      const reloginResponse = await submitLoginForm(page, PRIMARY_ADMIN.username, resetResult.temporaryPassword)
      expect(reloginResponse.status()).toBe(200)
      await expect(page).toHaveURL(/\/change-password$/)
      await expect(page.getByRole('heading', { name: '首次登录修改密码' })).toBeVisible()

      // 完成改密恢复正常状态供后续场景使用
      await page.getByPlaceholder('请输入当前密码').fill(resetResult.temporaryPassword)
      await page.getByPlaceholder('请输入新密码').fill(SECOND_NEW_PASSWORD)
      await page.getByPlaceholder('请再次输入新密码').fill(SECOND_NEW_PASSWORD)

      const changePasswordResponsePromise = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/session/password') && res.request().method() === 'POST',
      )
      await page.getByRole('button', { name: '确认修改密码' }).click()
      expect((await changePasswordResponsePromise).status()).toBe(200)

      await expect(page).toHaveURL(/\/platform\/admins(?:\?.*)?$/)
      await expect(
        page.getByRole('grid', { name: '平台管理员列表' }).getByRole('row').filter({ hasText: PRIMARY_ADMIN.username }),
      ).toBeVisible()

      expect(pageErrors).toEqual([])
    } finally {
      await context.close()
    }
  })

  test('场景 3：唯一平台管理员保护（禁用与强制下线均返回 409 LAST_PLATFORM_ADMIN 且状态不变）', async ({
    browser,
    fullstack,
  }) => {
    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await context.newPage()
      const pageErrors = trackPageErrors(page)

      await loginIntoPlatformWorkspace(page, PRIMARY_ADMIN.username, SECOND_NEW_PASSWORD)
      await expect(page.getByText('共 1 位管理员')).toBeVisible()

      const table = page.getByRole('grid', { name: '平台管理员列表' })
      const adminRow = table.getByRole('row').filter({ hasText: PRIMARY_ADMIN.username })
      await expect(adminRow).toContainText('启用')

      // 1. 尝试禁用唯一平台管理员
      await adminRow.getByRole('button', { name: '禁用' }).click()
      const disableDialog = page.getByRole('alertdialog')
      await expect(disableDialog).toBeVisible()
      await expect(disableDialog).toContainText('确认禁用平台管理员')

      const disableResponsePromise = page.waitForResponse(
        (res) => /\/api\/v1\/platform\/admins\/[^/]+\/status$/.test(res.url()) && res.request().method() === 'PUT',
      )
      await disableDialog.getByRole('button', { name: '确认禁用' }).click()
      const disableResponse = await disableResponsePromise
      expect(disableResponse.status()).toBe(409)
      expect((await readErrorCode(disableResponse)).code).toBe('LAST_PLATFORM_ADMIN')

      await expect(disableDialog).toBeHidden()
      await expect(page.getByRole('alert')).toContainText('系统至少需要保留 1 名可用平台管理员，无法执行该操作')
      await expect(adminRow).toContainText('启用')
      await expect(page).toHaveURL(/\/platform\/admins(?:\?.*)?$/)

      // 关闭上一条提示，确保后续断言准确验证强制下线的拒绝提示
      await page.getByRole('button', { name: '关闭提示' }).click()
      await expect(page.getByRole('alert')).toHaveCount(0)

      // 2. 尝试强制下线唯一平台管理员
      await adminRow.getByRole('button', { name: '强制下线' }).click()
      const forceLogoutDialog = page.getByRole('alertdialog')
      await expect(forceLogoutDialog).toBeVisible()
      await expect(forceLogoutDialog).toContainText('确认强制下线')

      const forceLogoutResponsePromise = page.waitForResponse(
        (res) =>
          /\/api\/v1\/platform\/admins\/[^/]+\/force-logout$/.test(res.url()) && res.request().method() === 'POST',
      )
      await forceLogoutDialog.getByRole('button', { name: '确认强制下线' }).click()
      const forceLogoutResponse = await forceLogoutResponsePromise
      expect(forceLogoutResponse.status()).toBe(409)
      expect((await readErrorCode(forceLogoutResponse)).code).toBe('LAST_PLATFORM_ADMIN')

      await expect(forceLogoutDialog).toBeHidden()
      await expect(page.getByRole('alert')).toContainText('系统至少需要保留 1 名可用平台管理员，无法执行该操作')
      await expect(adminRow).toContainText('启用')
      await expect(page).toHaveURL(/\/platform\/admins(?:\?.*)?$/)

      // 确认当前会话依然有效，重新拉取列表仍正常返回 200 且状态仍为启用
      const verifyListPromise = page.waitForResponse(
        (res) => res.url().includes('/api/v1/platform/admins') && res.request().method() === 'GET',
      )
      await page.getByRole('button', { name: '刷新' }).click()
      expect((await verifyListPromise).status()).toBe(200)
      await expect(adminRow).toContainText('启用')

      expect(pageErrors).toEqual([])
    } finally {
      await context.close()
    }
  })

  test('场景 4：双标签页同时收到 AUTH_TOKEN_EXPIRED 时仅发起 1 次真实刷新且双页自动恢复', async ({
    browser,
    fullstack,
  }) => {
    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const tabA = await context.newPage()
      const tabB = await context.newPage()
      const tabAErrors = trackPageErrors(tabA)
      const tabBErrors = trackPageErrors(tabB)

      // 标签页 A 登录进入平台工作区
      await loginIntoPlatformWorkspace(tabA, PRIMARY_ADMIN.username, SECOND_NEW_PASSWORD)

      // 同一上下文中标签页 B 打开平台工作区并等待加载完成（完成初始引导刷新与广播同步）
      const tabBBootstrapRefreshPromise = tabB.waitForResponse(
        (res) =>
          res.url().endsWith('/api/v1/session/refresh') && res.request().method() === 'POST' && res.status() === 200,
      )
      const tabBInitialListPromise = tabB.waitForResponse(
        (res) =>
          res.url().includes('/api/v1/platform/admins') && res.request().method() === 'GET' && res.status() === 200,
      )
      await tabB.goto('/platform/admins')
      const tabBBootstrapRefresh = await tabBBootstrapRefreshPromise
      const bootstrapAccessToken = await readAccessTokenFromRefreshResponse(tabBBootstrapRefresh)
      const bootstrapTokenIat = readJwtIssuedAtSecond(bootstrapAccessToken)
      await tabBInitialListPromise
      await expect(
        tabB.getByRole('grid', { name: '平台管理员列表' }).getByRole('row').filter({ hasText: PRIMARY_ADMIN.username }),
      ).toBeVisible()

      // JWT 访问令牌载荷仅含 {sub, sid, sv, iat, exp}（整秒粒度）；真实过期必然发生在 iat 之后的整秒，
      // 模拟到期信号前等待时钟跨过当前整秒，确保真实后端刷出的新令牌与被拦截的旧令牌严格不同。
      await expect
        .poll(() => Math.floor(Date.now() / 1000), { timeout: 3_000, intervals: [50] })
        .toBeGreaterThan(bootstrapTokenIat)

      // 从双标签页均已就绪后开始计数发往真实后端的 POST /api/v1/session/refresh 请求
      const refreshRequests: string[] = []
      const refreshResponseStatuses: number[] = []
      const refreshedAccessTokens: string[] = []
      context.on('request', (request) => {
        if (request.url().endsWith('/api/v1/session/refresh') && request.method() === 'POST') {
          refreshRequests.push(request.url())
        }
      })
      context.on('response', (response) => {
        if (response.url().endsWith('/api/v1/session/refresh') && response.request().method() === 'POST') {
          refreshResponseStatuses.push(response.status())
          if (response.status() === 200) {
            void readAccessTokenFromRefreshResponse(response).then((token) => {
              refreshedAccessTokens.push(token)
            })
          }
        }
      })

      // 构造两页同步屏障：拦截两页各 1 次 GET /api/v1/platform/admins，待双页均抵达后同时返回 401 AUTH_TOKEN_EXPIRED
      let arrivedCount = 0
      let releaseBothTabs!: () => void
      const bothTabsArrived = new Promise<void>((resolve) => {
        releaseBothTabs = resolve
      })
      let markTabBArrived!: () => void
      const tabBArrived = new Promise<void>((resolve) => {
        markTabBArrived = resolve
      })

      const expiredPayload = JSON.stringify({
        code: 'AUTH_TOKEN_EXPIRED',
        message: '访问令牌已过期，请刷新会话',
        detail: null,
      })

      let tabAIntercepted = false
      let tabBIntercepted = false

      const interceptOncePerTab = async (tabLabel: 'A' | 'B', route: Parameters<Parameters<Page['route']>[1]>[0]) => {
        if (route.request().method() !== 'GET') {
          await route.continue()
          return
        }
        const alreadyIntercepted = tabLabel === 'A' ? tabAIntercepted : tabBIntercepted
        if (alreadyIntercepted) {
          await route.continue()
          return
        }
        if (tabLabel === 'A') {
          tabAIntercepted = true
        } else {
          tabBIntercepted = true
          markTabBArrived()
        }
        arrivedCount += 1
        if (arrivedCount === 2) {
          releaseBothTabs()
        }
        await bothTabsArrived
        await route.fulfill({
          status: 401,
          contentType: 'application/json',
          body: expiredPayload,
        })
      }

      await tabA.route('**/api/v1/platform/admins*', (route) => interceptOncePerTab('A', route))
      await tabB.route('**/api/v1/platform/admins*', (route) => interceptOncePerTab('B', route))

      const tabARecoveredResponse = tabA.waitForResponse(
        (res) =>
          res.url().includes('/api/v1/platform/admins') && res.request().method() === 'GET' && res.status() === 200,
      )
      const tabBRecoveredResponse = tabB.waitForResponse(
        (res) =>
          res.url().includes('/api/v1/platform/admins') && res.request().method() === 'GET' && res.status() === 200,
      )

      // 先在当前聚焦的标签页 B 触发请求进入屏障，再触发标签页 A，确保两页同时收到 401 并发竞争刷新锁
      await tabB.getByRole('button', { name: '刷新' }).click()
      await tabBArrived
      await tabA.getByRole('button', { name: '刷新' }).click()

      await Promise.all([tabARecoveredResponse, tabBRecoveredResponse])

      await tabA.unroute('**/api/v1/platform/admins*')
      await tabB.unroute('**/api/v1/platform/admins*')

      // 严格断言：两页均被触发 401，但发往真实后端的刷新请求总数恰好为 1 次且返回 200 新访问令牌
      expect(tabAIntercepted).toBe(true)
      expect(tabBIntercepted).toBe(true)
      expect(refreshRequests).toHaveLength(1)
      expect(refreshResponseStatuses).toEqual([200])
      await expect.poll(() => refreshedAccessTokens.length).toBe(1)
      expect(refreshedAccessTokens[0]).not.toBe(bootstrapAccessToken)

      // 两个标签页均保留在平台工作区并正常渲染数据，无错误提示
      for (const tab of [tabA, tabB]) {
        await expect(tab).toHaveURL(/\/platform\/admins(?:\?.*)?$/)
        await expect(
          tab
            .getByRole('grid', { name: '平台管理员列表' })
            .getByRole('row')
            .filter({ hasText: PRIMARY_ADMIN.username }),
        ).toBeVisible()
        await expect(tab.getByRole('alert')).toHaveCount(0)
      }

      // 恢复后再次分别向真实后端发起业务请求，确认当前会话未被重放检测吊销且未额外触发刷新
      for (const tab of [tabA, tabB]) {
        const postRecoveryListPromise = tab.waitForResponse(
          (res) => res.url().includes('/api/v1/platform/admins') && res.request().method() === 'GET',
        )
        await tab.getByRole('button', { name: '刷新' }).click()
        expect((await postRecoveryListPromise).status()).toBe(200)
      }
      expect(refreshRequests).toHaveLength(1)

      expect(tabAErrors).toEqual([])
      expect(tabBErrors).toEqual([])
    } finally {
      await context.close()
    }
  })

  test('场景 5：跨标签页同步退出（标签页 A 退出后，标签页 B 自动回到登录页）', async ({ browser, fullstack }) => {
    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const tabA = await context.newPage()
      const tabB = await context.newPage()
      const tabAErrors = trackPageErrors(tabA)
      const tabBErrors = trackPageErrors(tabB)

      await loginIntoPlatformWorkspace(tabA, PRIMARY_ADMIN.username, SECOND_NEW_PASSWORD)

      const tabBListPromise = tabB.waitForResponse(
        (res) =>
          res.url().includes('/api/v1/platform/admins') && res.request().method() === 'GET' && res.status() === 200,
      )
      await tabB.goto('/platform/admins')
      await tabBListPromise
      await expect(
        tabB.getByRole('grid', { name: '平台管理员列表' }).getByRole('row').filter({ hasText: PRIMARY_ADMIN.username }),
      ).toBeVisible()

      // 标签页 A 点击退出登录
      const logoutResponsePromise = tabA.waitForResponse(
        (res) => res.url().endsWith('/api/v1/session/logout') && res.request().method() === 'POST',
      )
      await tabA.getByRole('button', { name: '退出登录' }).click()
      expect((await logoutResponsePromise).status()).toBe(204)

      // 标签页 A 与标签页 B 均自动回到登录页
      await expect(tabA).toHaveURL(/\/login$/)
      await expect(tabA.getByRole('heading', { name: '账号登录' })).toBeVisible()

      await expect(tabB).toHaveURL(/\/login$/)
      await expect(tabB.getByRole('heading', { name: '账号登录' })).toBeVisible()

      // 刷新标签页 B 确认后端会话已真实撤销，无法恢复登录态
      await tabB.reload()
      await expect(tabB).toHaveURL(/\/login$/)
      await expect(tabB.getByRole('heading', { name: '账号登录' })).toBeVisible()

      expect(tabAErrors).toEqual([])
      expect(tabBErrors).toEqual([])
    } finally {
      await context.close()
    }
  })

  test('场景 6：独立账号连续输错 5 次密码触发 429 RATE_LIMITED 并展示中文锁定及剩余等待时间', async ({
    browser,
    fullstack,
  }) => {
    const lockoutAccount = await fullstack.createPlatformAdmin(LOCKOUT_ADMIN)

    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await context.newPage()
      const pageErrors = trackPageErrors(page)

      await page.goto('/login')
      await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()

      // 第 1–4 次输错密码返回 401 AUTH_INVALID_CREDENTIALS
      for (let attempt = 1; attempt <= 4; attempt += 1) {
        const res = await submitLoginForm(page, lockoutAccount.username, WRONG_PASSWORD)
        expect(res.status()).toBe(401)
        expect((await readErrorCode(res)).code).toBe('AUTH_INVALID_CREDENTIALS')
        await expect(page.getByRole('alert')).toContainText('账号或密码错误')
      }

      // 第 5 次输错密码触发真实后端 429 RATE_LIMITED
      const lockedResponse = await submitLoginForm(page, lockoutAccount.username, WRONG_PASSWORD)
      expect(lockedResponse.status()).toBe(429)
      const lockedPayload = await readErrorCode(lockedResponse)
      expect(lockedPayload.code).toBe('RATE_LIMITED')
      expect(typeof lockedPayload.detail?.retry_after_seconds).toBe('number')
      expect(Number(lockedPayload.detail?.retry_after_seconds)).toBeGreaterThan(0)

      const lockoutPattern = /登录失败次数过多，请\s+\d+\s+(?:分钟（\d+\s*秒）|分\s+\d+\s+秒|秒)后再试/
      await expect(page.getByRole('alert')).toContainText(lockoutPattern)
      await expect(page).toHaveURL(/\/login$/)

      // 锁定期间即使输入正确初始密码仍被真实后端以 429 RATE_LIMITED 拒绝
      const blockedValidAttempt = await submitLoginForm(page, lockoutAccount.username, lockoutAccount.initialPassword)
      expect(blockedValidAttempt.status()).toBe(429)
      expect((await readErrorCode(blockedValidAttempt)).code).toBe('RATE_LIMITED')
      await expect(page.getByRole('alert')).toContainText(lockoutPattern)
      await expect(page).toHaveURL(/\/login$/)

      expect(pageErrors).toEqual([])
    } finally {
      await context.close()
    }
  })
})
