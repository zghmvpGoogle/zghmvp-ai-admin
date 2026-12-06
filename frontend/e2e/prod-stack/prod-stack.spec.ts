import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import https from 'node:https'
import path from 'node:path'

import { expect, test } from '@playwright/test'

import {
  BASE_URL,
  DEPLOY_DIR,
  HTTP_BASE_URL,
  MAINTENANCE_SWITCH,
  REPO_ROOT,
  ensureSecretsPrepared,
  extractOneTimePassword,
  queryGlitchTipEvents,
  requestRaw,
  runCompose,
  runOpsCli,
  setupGlitchTipProject,
  waitUntil,
  type GlitchTipSetup,
} from './harness'

const ADMIN_USERNAME = 'prodopsadmin'
const ADMIN_FINAL_PASSWORD = 'ProdOps#2026!Secure'
const CANARY_PHONE = '13812345678'
const CANARY_EMAIL = 'canary_alpha_secret@example.com'
const CANARY_POST_MEMBER = 'post_restore_member_alpha'

interface StackState {
  glitchtip: GlitchTipSetup
  adminAccountId: string
  platformToken: string
  alphaToken: string
  betaToken: string
  refreshCookies: string[]
  alphaTenantId: string
  betaTenantId: string
  alphaExportId: string
  alphaRootDeptId: string
  betaRootDeptId: string
  alphaStorageKey: string | null
  secretsForbiddenInLogs: string[]
}

const state: StackState = {
  glitchtip: { projectId: '1', publicKey: '', internalDsn: '', frontendDsn: '' },
  adminAccountId: '',
  platformToken: '',
  alphaToken: '',
  betaToken: '',
  refreshCookies: [],
  alphaTenantId: '',
  betaTenantId: '',
  alphaExportId: '',
  alphaRootDeptId: '',
  betaRootDeptId: '',
  alphaStorageKey: null,
  secretsForbiddenInLogs: [ADMIN_FINAL_PASSWORD, CANARY_PHONE, CANARY_EMAIL],
}

async function apiJson(
  apiPath: string,
  options?: { method?: string; token?: string; body?: unknown; extraHeaders?: Record<string, string> },
): Promise<{ status: number; headers: Record<string, string | string[] | undefined>; data: Record<string, unknown> }> {
  const headers: Record<string, string> = {
    'X-Requested-With': 'XMLHttpRequest',
    ...options?.extraHeaders,
  }
  if (options?.token) {
    headers.Authorization = `Bearer ${options.token}`
  }
  let rawBody: string | undefined
  if (options?.body !== undefined) {
    headers['Content-Type'] = 'application/json'
    rawBody = JSON.stringify(options.body)
  }
  const resp = await requestRaw(`${BASE_URL}${apiPath}`, {
    method: options?.method ?? 'GET',
    headers,
    body: rawBody,
  })
  let parsed: Record<string, unknown>
  try {
    parsed = JSON.parse(resp.text) as Record<string, unknown>
  } catch {
    parsed = { raw: resp.text }
  }
  return { status: resp.status, headers: resp.headers, data: parsed }
}

async function loginPending(username: string, password: string): Promise<{ token: string; cookies: string[] }> {
  const resp = await requestRaw(`${BASE_URL}/api/v1/session/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
    body: JSON.stringify({ login: username, password }),
  })
  expect(resp.status, `登录 ${username} 失败：${resp.text}`).toBe(200)
  const parsed = JSON.parse(resp.text) as { access_token: string }
  const rawSetCookie = resp.headers['set-cookie']
  const setCookies = Array.isArray(rawSetCookie) ? rawSetCookie : []
  return { token: parsed.access_token, cookies: setCookies }
}

async function enterPlatform(pendingToken: string): Promise<string> {
  const res = await apiJson('/api/v1/session/platform', {
    method: 'POST',
    token: pendingToken,
  })
  expect(res.status, `进入平台工作区失败：${JSON.stringify(res.data)}`).toBe(200)
  return String(res.data.access_token)
}

async function enterTenant(pendingToken: string, tenantId: string): Promise<string> {
  const res = await apiJson('/api/v1/session/tenant', {
    method: 'POST',
    token: pendingToken,
    body: { tenant_id: tenantId },
  })
  expect(res.status, `进入租户 ${tenantId} 失败：${JSON.stringify(res.data)}`).toBe(200)
  return String(res.data.access_token)
}

function assertSecurityHeaders(headers: Record<string, string | string[] | undefined>, label: string): void {
  const h = (name: string) => {
    const val = headers[name.toLowerCase()]
    return Array.isArray(val) ? val.join(', ') : (val ?? '')
  }
  expect(h('strict-transport-security'), `${label} 缺少 HSTS`).toContain('max-age=31536000')
  expect(h('x-content-type-options'), `${label} 缺少 nosniff`).toBe('nosniff')
  expect(h('x-frame-options'), `${label} 缺少 X-Frame-Options`).toBe('DENY')
  expect(h('referrer-policy'), `${label} 缺少 Referrer-Policy`).toBe('same-origin')
  expect(h('permissions-policy'), `${label} 缺少 Permissions-Policy`).toContain('camera=()')
  expect(h('cross-origin-opener-policy'), `${label} 缺少 COOP`).toBe('same-origin')
  const csp = h('content-security-policy')
  expect(csp, `${label} 缺少 CSP`).toContain("default-src 'self'")
  expect(csp, `${label} CSP 必须限制脚本`).toContain("script-src 'self'")
  expect(csp, `${label} CSP 必须禁止 frame-ancestors`).toContain("frame-ancestors 'none'")
  // server_tokens off -> Server 头不得包含版本号
  const server = h('server')
  expect(server, `${label} 泄露 Nginx 版本号：${server}`).not.toMatch(/nginx\/\d/i)
}

test.describe.serial('S7A-P3（C1）生产形态全链路安全与运维验收', () => {
  test.beforeAll(async () => {
    ensureSecretsPrepared()
    fs.rmSync(MAINTENANCE_SWITCH, { force: true })

    if (process.env.PROD_STACK_EXTERNAL !== '1') {
      // 1. 拉起基础设施容器（Postgres 18 + GlitchTip + Valkey + Egress）
      runCompose(['up', '-d', 'postgres', 'glitchtip-valkey', 'glitchtip', 'egress'], { timeoutMs: 240_000 })
      await waitUntil(
        () => {
          const r = runCompose(['exec', '-T', 'postgres', 'pg_isready', '-U', 'postgres', '-d', 'postgres'], {
            allowFail: true,
          })
          return r.status === 0
        },
        { timeoutMs: 90_000, label: 'postgres 就绪' },
      )

      // 2. 通过 ops 容器执行维护升级命令完成首次平台库迁移与双账号最小权限授权
      runOpsCli(['maintenance', 'upgrade', '--release', process.env.APP_RELEASE || 'ci-test'], { timeoutMs: 120_000 })

      // 3. 拉起 web、worker 与 nginx
      runCompose(['up', '-d', 'web', 'worker', 'nginx'], { timeoutMs: 180_000 })
    }

    // 4. 等待整站就绪探针 200、Worker 活跃心跳与 GlitchTip 就绪
    await waitUntil(
      async () => {
        const r = await requestRaw(`${BASE_URL}/api/v1/health/ready`)
        return r.status === 200
      },
      { timeoutMs: 90_000, label: 'Nginx /api/v1/health/ready 200' },
    )
    await waitUntil(
      () => {
        const r = runOpsCli(['ops', 'worker-health'], { allowFail: true, timeoutMs: 20_000 })
        return r.status === 0
      },
      { timeoutMs: 90_000, label: 'worker-health 活跃心跳' },
    )
    await waitUntil(
      () => {
        const r = runCompose(
          [
            'exec',
            '-T',
            'glitchtip',
            'python',
            '-c',
            "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/_health/', timeout=3).status == 200 else 1)",
          ],
          { allowFail: true, timeoutMs: 15_000 },
        )
        return r.status === 0
      },
      { timeoutMs: 150_000, label: 'GlitchTip /_health/' },
    )

    // 5. 初始化 GlitchTip 演练项目
    state.glitchtip = setupGlitchTipProject()

    // 6. 通过正式 CLI 创建首个平台管理员并修改初始密码
    const createAdmin = runOpsCli([
      'create-platform-admin',
      '--username',
      ADMIN_USERNAME,
      '--display-name',
      '生产演练管理员',
      '--email',
      'prodops@example.com',
    ])
    const initPassword = extractOneTimePassword(createAdmin.stdout)
    state.secretsForbiddenInLogs.push(initPassword)

    const pendingInit = await loginPending(ADMIN_USERNAME, initPassword)
    const chgPw = await apiJson('/api/v1/session/password', {
      method: 'POST',
      token: pendingInit.token,
      body: {
        current_password: initPassword,
        new_password: ADMIN_FINAL_PASSWORD,
        new_password_confirm: ADMIN_FINAL_PASSWORD,
      },
    })
    expect(chgPw.status, `修改初始密码失败：${JSON.stringify(chgPw.data)}`).toBe(200)

    const pending = await loginPending(ADMIN_USERNAME, ADMIN_FINAL_PASSWORD)
    state.refreshCookies = pending.cookies
    const me = await apiJson('/api/v1/session/me', { token: pending.token })
    expect(me.status).toBe(200)
    state.adminAccountId = (me.data.account as { account_id: string }).account_id
    state.platformToken = await enterPlatform(pending.token)

    // 7. 将 monitoring.server_dsn 指向内部 GlitchTip（验证后端配置与监控通道）
    const platSettings = await apiJson('/api/v1/platform/settings', {
      token: state.platformToken,
    })
    expect(platSettings.status).toBe(200)
    const setDsn = await apiJson('/api/v1/platform/settings', {
      method: 'PUT',
      token: state.platformToken,
      body: {
        expected_version: platSettings.data.config_version as number,
        changes: [
          {
            key: 'monitoring.server_dsn',
            action: 'set_secret',
            secret: state.glitchtip.internalDsn,
          },
        ],
      },
    })
    expect(setDsn.status, `配置平台参数失败：${JSON.stringify(setDsn.data)}`).toBe(200)

    // 8. 创建基础套餐并经真实 worker 开通双租户 alpha / beta
    const permOpts = await apiJson('/api/v1/platform/plans/permission-options', {
      token: state.platformToken,
    })
    expect(permOpts.status).toBe(200)
    const permGroups = permOpts.data as unknown as Array<{ permissions: Array<{ code: string }> }>
    const allTenantPerms = permGroups.flatMap((g) => g.permissions.map((p) => p.code))
    expect(allTenantPerms.length).toBeGreaterThan(0)

    const planResp = await apiJson('/api/v1/platform/plans', {
      method: 'POST',
      token: state.platformToken,
      body: {
        code: 'prod_basic',
        name: '生产演练基础套餐',
        permission_codes: allTenantPerms,
      },
    })
    expect(planResp.status, `创建套餐失败：${JSON.stringify(planResp.data)}`).toBe(201)
    const planId = planResp.data.plan_id as string

    for (const code of ['alpha', 'beta'] as const) {
      const createT = await apiJson('/api/v1/platform/tenants', {
        method: 'POST',
        token: state.platformToken,
        body: {
          code,
          name: code === 'alpha' ? '演练租户 Alpha' : '演练租户 Beta',
          plan_id: planId,
          initial_admin: { mode: 'existing', account_id: state.adminAccountId },
        },
      })
      expect(createT.status, `开通租户 ${code} 失败：${JSON.stringify(createT.data)}`).toBe(202)
      const createdTenantId =
        (createT.data.tenant as { tenant_id?: string } | undefined)?.tenant_id ?? (createT.data.tenant_id as string)
      if (code === 'alpha') {
        state.alphaTenantId = createdTenantId
      } else {
        state.betaTenantId = createdTenantId
      }
    }

    // 等待真实 worker 完成双租户 6 步开通直至全部 ready
    for (const tid of [state.alphaTenantId, state.betaTenantId]) {
      await waitUntil(
        async () => {
          const tResp = await apiJson(`/api/v1/platform/tenants/${tid}`, {
            token: state.platformToken,
          })
          return tResp.status === 200 && tResp.data.status === 'ready'
        },
        { timeoutMs: 90_000, label: `租户 ${tid} 开通就绪` },
      )
    }

    // 9. 在 alpha 租户种下含哨兵手机号/邮箱的员工并触发一次正式导出（用于 x_accel 下载与日志零泄露校验）
    const pAlpha = await loginPending(ADMIN_USERNAME, ADMIN_FINAL_PASSWORD)
    state.alphaToken = await enterTenant(pAlpha.token, state.alphaTenantId)
    const alphaToken = state.alphaToken
    const alphaDepts = await apiJson('/api/v1/tenant/org/departments', {
      token: alphaToken,
    })
    expect(alphaDepts.status).toBe(200)
    state.alphaRootDeptId = (alphaDepts.data.root as { department_id: string }).department_id

    const empResp = await apiJson('/api/v1/tenant/users/employees', {
      method: 'POST',
      token: alphaToken,
      body: {
        account: {
          mode: 'new',
          username: 'alpha_canary_emp',
          display_name: '哨兵员工甲',
          email: CANARY_EMAIL,
        },
        employee_no: 'ALPHA001',
        display_name: '哨兵员工甲',
        phone: CANARY_PHONE,
        primary_department_id: state.alphaRootDeptId,
      },
    })
    expect(empResp.status, `创建哨兵员工失败：${JSON.stringify(empResp.data)}`).toBe(201)

    // 触发正式导出（生成水印 .xlsx 落盘用于 x_accel 下载验证）
    const expResp = await apiJson('/api/v1/tenant/users/exports', {
      method: 'POST',
      token: alphaToken,
      body: { scope: 'all_filtered' },
    })
    expect([201, 202]).toContain(expResp.status)
    state.alphaExportId = expResp.data.export_id as string
    await waitUntil(
      async () => {
        const g = await apiJson(`/api/v1/tenant/users/exports/${state.alphaExportId}`, {
          token: alphaToken,
        })
        return g.status === 200 && g.data.status === 'ready'
      },
      { timeoutMs: 60_000, label: 'alpha 正式导出就绪' },
    )

    const pBeta = await loginPending(ADMIN_USERNAME, ADMIN_FINAL_PASSWORD)
    state.betaToken = await enterTenant(pBeta.token, state.betaTenantId)
    const betaToken = state.betaToken
    const betaDepts = await apiJson('/api/v1/tenant/org/departments', {
      token: betaToken,
    })
    expect(betaDepts.status).toBe(200)
    state.betaRootDeptId = (betaDepts.data.root as { department_id: string }).department_id
  })

  test('1. 容器安全边界、TLS 301、安全头与 CSP、.map 404 及亮暗双主题 0 console/CSP 错误', async ({ page }) => {
    // nginx -t 校验通过
    runCompose(['exec', '-T', 'nginx', 'nginx', '-t'])

    // web 容器绝不含 MIGRATION_DATABASE_URL 与 BACKUP_ROOT
    const webEnv = runCompose(['exec', '-T', 'web', 'env']).stdout
    expect(webEnv).not.toContain('MIGRATION_DATABASE_URL')
    expect(webEnv).not.toContain('BACKUP_ROOT')

    // HTTP 80 -> 301 HTTPS
    const httpResp = await requestRaw(`${HTTP_BASE_URL}/`)
    expect(httpResp.status).toBe(301)
    expect(httpResp.headers.location ?? '').toMatch(/^https:\/\//)

    // HTTPS HTML 与 API 全部安全头与 CSP
    const htmlResp = await requestRaw(`${BASE_URL}/`)
    expect(htmlResp.status).toBe(200)
    assertSecurityHeaders(htmlResp.headers, 'HTML 首页')

    const healthResp = await requestRaw(`${BASE_URL}/api/v1/health`)
    expect(healthResp.status).toBe(200)
    assertSecurityHeaders(healthResp.headers, '/api/v1/health')

    // .map 源码映射必须 404
    const mapResp = await requestRaw(`${BASE_URL}/assets/index.js.map`)
    expect(mapResp.status).toBe(404)
    assertSecurityHeaders(mapResp.headers, '.map 404')

    // 浏览器遍历登录、平台工作区、租户工作区（亮暗双主题）：0 console.error、0 pageerror、0 CSP 违规
    const errors: string[] = []
    let loggedIn = false
    page.on('console', (msg) => {
      if (msg.type() !== 'error') return
      const text = msg.text()
      const locUrl = msg.location().url
      // 未登录态打开 /login 时前端会探测一次 HttpOnly refresh Cookie，服务端预期返回 401
      if (!loggedIn && text.includes('status of 401') && locUrl.endsWith('/api/v1/session/refresh')) {
        return
      }
      errors.push(`console.error: ${text}`)
    })
    page.on('pageerror', (err) => {
      errors.push(`pageerror: ${err.message}`)
    })
    await page.addInitScript(() => {
      window.addEventListener('securitypolicyviolation', (ev) => {
        console.error(`CSP_VIOLATION: ${ev.violatedDirective} -> ${ev.blockedURI}`)
      })
    })

    await page.goto(`${BASE_URL}/login`, { waitUntil: 'domcontentloaded' })
    await page.getByPlaceholder('请输入用户名或邮箱').fill(ADMIN_USERNAME)
    await page.getByPlaceholder('请输入密码').fill(ADMIN_FINAL_PASSWORD)
    await page.getByRole('button', { name: '登录' }).click()
    await page.waitForURL(/\/select-tenant|\/platform/, { timeout: 20_000 })
    loggedIn = true

    // 通过侧栏 SPA 导航遍历平台主要页面（亮暗双主题；注意已登录页面持有 SSE 长连接，不用 networkidle）
    if (page.url().includes('/select-tenant')) {
      await page
        .getByRole('button', { name: /进入平台|平台管理/ })
        .first()
        .click()
      await page.waitForURL(/\/platform/, { timeout: 20_000 })
    }
    await expect(page.locator('main')).toBeVisible({ timeout: 15_000 })
    for (const platPath of ['/platform/tenants', '/platform/plans', '/platform/settings']) {
      const link = page.locator(`a[href="${platPath}"]`).first()
      await expect(link).toBeVisible({ timeout: 10_000 })
      await link.click()
      await page.waitForURL(new RegExp(platPath.replace(/\//g, '\\/')), { timeout: 15_000 })
      await expect(page.locator('main')).toBeVisible({ timeout: 10_000 })
      await page.waitForTimeout(300)
      await page.evaluate(() => {
        document.documentElement.classList.add('dark')
      })
      await page.waitForTimeout(200)
      await page.evaluate(() => {
        document.documentElement.classList.remove('dark')
      })
    }

    // 通过顶栏工作区切换器进入租户 alpha 工作区（纯 SPA 导航，不重复触发冷启动 refresh）
    await page.getByTestId('workspace-switcher-trigger').click()
    await expect(page.getByText('演练租户 Alpha').first()).toBeVisible({ timeout: 15_000 })
    await page.getByText('演练租户 Alpha').first().click()
    await page.waitForURL(/\/(?!select-tenant|login|platform)/, { timeout: 20_000 })
    await expect(page.locator('main')).toBeVisible({ timeout: 15_000 })
    for (const tenantPath of ['/system/users', '/system/files', '/system/settings']) {
      const link = page.locator(`a[href="${tenantPath}"]`).first()
      await expect(link).toBeVisible({ timeout: 10_000 })
      await link.click()
      await page.waitForURL(new RegExp(tenantPath.replace(/\//g, '\\/')), { timeout: 15_000 })
      await expect(page.locator('main')).toBeVisible({ timeout: 10_000 })
      await page.waitForTimeout(300)
      await page.evaluate(() => {
        document.documentElement.classList.add('dark')
      })
      await page.waitForTimeout(200)
      await page.evaluate(() => {
        document.documentElement.classList.remove('dark')
      })
    }
    // 点击顶栏「后台任务中心」抽屉 -> 「进入任务中心」进入 /tasks（亮暗双主题）
    await page.getByRole('button', { name: '后台任务中心' }).click()
    await page.getByRole('button', { name: '进入任务中心' }).click()
    await page.waitForURL(/\/tasks/, { timeout: 15_000 })
    await expect(page.locator('main')).toBeVisible({ timeout: 10_000 })
    await page.evaluate(() => {
      document.documentElement.classList.add('dark')
    })
    await page.waitForTimeout(200)
    await page.evaluate(() => {
      document.documentElement.classList.remove('dark')
    })

    expect(errors, `浏览器出现控制台错误或 CSP 违规：\n${errors.join('\n')}`).toEqual([])
  })

  test('2. FILE_DELIVERY_MODE=x_accel 内部文件下载、直访 /_protected_files 404、跨租户与路径穿越拒绝', async () => {
    const alphaToken = state.alphaToken

    // 1. 经 API 下载 alpha 导出文件 -> 200、有效 Content-Disposition、真实 xlsx ZIP 魔数、带全部安全头
    const dlResp = await requestRaw(`${BASE_URL}/api/v1/tenant/users/exports/${state.alphaExportId}/file`, {
      headers: { Authorization: `Bearer ${alphaToken}`, 'X-Requested-With': 'XMLHttpRequest' },
    })
    expect(dlResp.status, `x_accel 下载失败：${dlResp.text}`).toBe(200)
    expect(dlResp.headers['content-disposition'] ?? '').toContain('attachment;')
    expect(dlResp.body.subarray(0, 2).toString('ascii')).toBe('PK')
    assertSecurityHeaders(dlResp.headers, 'x_accel 文件下载')

    // 2. 直接访问 Nginx internal 位置 /_protected_files/... -> 404
    const directProtected = await requestRaw(`${BASE_URL}/_protected_files/tenants/${state.alphaTenantId}/test`)
    expect(directProtected.status).toBe(404)

    // 3. 路径穿越尝试必须拒绝
    const traversal1 = await requestRaw(`${BASE_URL}/_protected_files/..%2F..%2Fetc/passwd`)
    expect([400, 403, 404]).toContain(traversal1.status)
    const traversal2 = await requestRaw(`${BASE_URL}/api/v1/tenant/files/..%2F..%2Fetc/download`, {
      headers: { Authorization: `Bearer ${alphaToken}` },
    })
    expect([400, 403, 404, 422]).toContain(traversal2.status)

    // 4. 租户 beta 令牌下载租户 alpha 导出文件 -> 404 / 403
    const betaToken = state.betaToken
    const crossDl = await requestRaw(`${BASE_URL}/api/v1/tenant/users/exports/${state.alphaExportId}/file`, {
      headers: { Authorization: `Bearer ${betaToken}`, 'X-Requested-With': 'XMLHttpRequest' },
    })
    expect([403, 404]).toContain(crossDl.status)
  })

  test('3. SSE 经 Nginx 代理不缓冲（事件 2 秒内到达）与切租户断流重连', async () => {
    const alphaToken = state.alphaToken
    const betaToken = state.betaToken

    // 先创建并发布一条租户公告，等待 worker 生成生效版本，随后在 SSE 建连状态下撤回以触发同步实时广播
    const draft = await apiJson('/api/v1/tenant/announcements', {
      method: 'POST',
      token: alphaToken,
      body: {
        title: 'SSE 实时推送演练公告',
        content: {
          type: 'doc',
          content: [{ type: 'paragraph', content: [{ type: 'text', text: '验证 Nginx SSE 不缓冲' }] }],
        },
        level: 'normal',
        enforced: false,
        targets: { all: true },
      },
    })
    expect(draft.status, `创建 SSE 演练公告草稿失败：${JSON.stringify(draft.data)}`).toBe(200)
    const announcementId = String(draft.data.id)
    const pub = await apiJson(`/api/v1/tenant/announcements/${announcementId}/publish`, {
      method: 'POST',
      token: alphaToken,
      body: { expected_version: draft.data.version as number },
    })
    expect(pub.status, `发布 SSE 演练公告失败：${JSON.stringify(pub.data)}`).toBe(200)
    await waitUntil(
      async () => {
        const detail = await apiJson(`/api/v1/tenant/announcements/${announcementId}`, { token: alphaToken })
        const versions = (detail.data.versions as Array<{ status: string }> | undefined) ?? []
        return detail.status === 200 && versions.some((v) => v.status === 'active')
      },
      { timeoutMs: 30_000, label: 'SSE 演练公告完成生效发布' },
    )

    // 打开原生 HTTPS SSE 流，验证响应头 X-Accel-Buffering: no 与撤回广播事件 2 秒内实时到达
    const sseResult = await new Promise<{
      status: number
      bufferingHeader: string
      latencyMs: number
      receivedEvent: boolean
    }>((resolve, reject) => {
      let triggeredAt = 0
      let receivedEvent = false
      const req = https.request(
        {
          hostname: 'localhost',
          port: new URL(BASE_URL).port,
          path: '/api/v1/events/stream',
          method: 'GET',
          headers: {
            Authorization: `Bearer ${alphaToken}`,
            Accept: 'text/event-stream',
          },
          rejectUnauthorized: false,
        },
        (res) => {
          const status = res.statusCode ?? 0
          const bufferingHeader = String(res.headers['x-accel-buffering'] ?? '')
          // 流建立后立即撤回公告，触发同步 pg_notify -> SseHub -> Nginx 实时推送
          setTimeout(() => {
            triggeredAt = Date.now()
            void apiJson(`/api/v1/tenant/announcements/${announcementId}/revoke`, {
              method: 'POST',
              token: alphaToken,
              body: { reason: '验证 Nginx SSE 不缓冲实时推送' },
            })
          }, 200)

          res.on('data', (chunk: Buffer) => {
            const text = chunk.toString('utf-8')
            if (triggeredAt > 0 && text.includes('announcement.changed')) {
              receivedEvent = true
              const latencyMs = Date.now() - triggeredAt
              req.destroy()
              resolve({ status, bufferingHeader, latencyMs, receivedEvent })
            }
          })
          setTimeout(() => {
            if (!receivedEvent) {
              req.destroy()
              resolve({ status, bufferingHeader, latencyMs: 9999, receivedEvent: false })
            }
          }, 8_000)
        },
      )
      req.on('error', (err) => {
        if (!receivedEvent) reject(err)
      })
      req.end()
    })

    expect(sseResult.status).toBe(200)
    expect(sseResult.bufferingHeader).toBe('no')
    expect(sseResult.receivedEvent).toBe(true)
    expect(sseResult.latencyMs).toBeLessThan(2_000)

    // 切换至租户 beta 令牌建立新的 SSE 连接，验证断流重连成功且带 X-Accel-Buffering: no
    const betaSse = await new Promise<{ status: number; bufferingHeader: string; gotInitialFrame: boolean }>(
      (resolve, reject) => {
        let settled = false
        const req = https.request(
          {
            hostname: 'localhost',
            port: new URL(BASE_URL).port,
            path: '/api/v1/events/stream',
            method: 'GET',
            headers: {
              Authorization: `Bearer ${betaToken}`,
              Accept: 'text/event-stream',
            },
            rejectUnauthorized: false,
          },
          (res) => {
            const status = res.statusCode ?? 0
            const bufferingHeader = String(res.headers['x-accel-buffering'] ?? '')
            res.on('data', (chunk: Buffer) => {
              if (!settled && chunk.toString('utf-8').length > 0) {
                settled = true
                req.destroy()
                resolve({ status, bufferingHeader, gotInitialFrame: true })
              }
            })
            setTimeout(() => {
              if (!settled) {
                settled = true
                req.destroy()
                resolve({ status, bufferingHeader, gotInitialFrame: false })
              }
            }, 4_000)
          },
        )
        req.on('error', (err) => {
          if (!settled) reject(err)
        })
        req.end()
      },
    )
    expect(betaSse.status).toBe(200)
    expect(betaSse.bufferingHeader).toBe('no')
    expect(betaSse.gotInitialFrame).toBe(true)
  })

  test('4. 同源零 CORS 头与刷新接口缺 X-Requested-With 被拒', async () => {
    // 跨源预检不得返回任何 Access-Control-Allow-* 头
    const preflight = await requestRaw(`${BASE_URL}/api/v1/session/login`, {
      method: 'OPTIONS',
      headers: {
        Origin: 'https://evil-attacker.example',
        'Access-Control-Request-Method': 'POST',
      },
    })
    for (const key of Object.keys(preflight.headers)) {
      expect(key.toLowerCase()).not.toMatch(/^access-control-allow-/)
    }

    // 刷新接口缺少 X-Requested-With 必须被拒
    const cookieHeader = state.refreshCookies.map((c) => c.split(';')[0]).join('; ')
    const badRefresh = await requestRaw(`${BASE_URL}/api/v1/session/refresh`, {
      method: 'POST',
      headers: { Cookie: cookieHeader },
    })
    expect([401, 403]).toContain(badRefresh.status)
  })

  test('5. 容器出网阻断（web / worker 禁止直连非白名单主机）与 render-egress --check 零漂移', () => {
    const checkScript = `
import socket, sys
try:
    s = socket.create_connection(("example.com", 443), timeout=3)
    s.close()
    sys.exit(0)
except Exception:
    sys.exit(42)
`
    for (const svc of ['web', 'worker'] as const) {
      const probe = runCompose(['exec', '-T', svc, 'python', '-c', checkScript], {
        allowFail: true,
        timeoutMs: 15_000,
      })
      expect(probe.status, `${svc} 容器竟能直连非白名单外网 example.com:443！`).toBe(42)
    }

    const drift = spawnSync(path.join(DEPLOY_DIR, 'scripts', 'render-egress.sh'), ['--check'], {
      cwd: REPO_ROOT,
      encoding: 'utf-8',
    })
    expect(drift.status, `出网白名单漂移检查失败：${drift.stdout}\n${drift.stderr}`).toBe(0)
  })

  test('6. 健康探针与停 Worker 触发 critical 告警、站内通知及恢复通知', async () => {
    const ready = await requestRaw(`${BASE_URL}/api/v1/health/ready`)
    expect(ready.status).toBe(200)
    expect(JSON.parse(ready.text)).toEqual({ status: 'ok' })

    // 停止 worker，并把 procrastinate_workers 心跳回拨 5 分钟以确定性越过 60 秒窗口（避免无意义空等 65s）
    runCompose(['stop', 'worker'])
    runCompose([
      'exec',
      '-T',
      '-u',
      'postgres',
      'postgres',
      'psql',
      '-U',
      'postgres',
      '-d',
      'zghmvp_platform',
      '-c',
      "UPDATE procrastinate_workers SET last_heartbeat = NOW() - INTERVAL '5 minutes';",
    ])

    // 执行 ops health-sweep --once -> worker 必须报 critical 且平台管理员收到站内告警通知
    runOpsCli(['ops', 'health-sweep', '--once'])

    const opsHealthDown = await apiJson('/api/v1/platform/ops/health', { token: state.platformToken })
    expect(opsHealthDown.status).toBe(200)
    const downComps = opsHealthDown.data.components as Array<{ key: string; status: string }>
    const downAlerts = opsHealthDown.data.open_alerts as Array<{ alert_key: string; severity: string }>
    const workerCompDown = downComps.find((c) => c.key === 'worker')
    expect(workerCompDown?.status).toBe('critical')
    expect(downAlerts.some((a) => a.alert_key === 'worker')).toBe(true)

    const notifsDown = await apiJson('/api/v1/me/notifications', {
      token: state.platformToken,
    })
    expect(notifsDown.status).toBe(200)
    expect(
      (notifsDown.data.items as Array<{ template_code: string }>).some((n) => n.template_code === 'ops.alert_critical'),
    ).toBe(true)

    // 恢复 worker，等待活跃心跳恢复，再跑 ops health-sweep --once -> worker 恢复 ok 且发送恢复通知
    runCompose(['start', 'worker'])
    await waitUntil(() => runOpsCli(['ops', 'worker-health'], { allowFail: true, timeoutMs: 20_000 }).status === 0, {
      timeoutMs: 60_000,
      label: 'worker 恢复活跃心跳',
    })
    runOpsCli(['ops', 'health-sweep', '--once'])

    const opsHealthUp = await apiJson('/api/v1/platform/ops/health', { token: state.platformToken })
    expect(opsHealthUp.status).toBe(200)
    const upComps = opsHealthUp.data.components as Array<{ key: string; status: string }>
    const upAlerts = opsHealthUp.data.open_alerts as Array<{ alert_key: string }>
    expect(upComps.find((c) => c.key === 'worker')?.status).toBe('ok')
    expect(upAlerts.some((a) => a.alert_key === 'worker')).toBe(false)

    const notifsUp = await apiJson('/api/v1/me/notifications', {
      token: state.platformToken,
    })
    expect(
      (notifsUp.data.items as Array<{ template_code: string }>).some((n) => n.template_code === 'ops.alert_resolved'),
    ).toBe(true)
  })

  test('7. 维护窗口 upgrade.sh：维护开关 503 SYSTEM_MAINTENANCE、前端全屏维护页、探针豁免与自动恢复审计', async ({
    page,
  }) => {
    // 先验证开启维护开关期间：/api/ 503 SYSTEM_MAINTENANCE、健康探针豁免 200、浏览器显示“系统维护中”
    fs.writeFileSync(MAINTENANCE_SWITCH, 'maintenance-drill\n', 'utf-8')
    try {
      const api503 = await requestRaw(`${BASE_URL}/api/v1/session/me`)
      expect(api503.status).toBe(503)
      expect((JSON.parse(api503.text) as { code: string }).code).toBe('SYSTEM_MAINTENANCE')

      const readyExempt = await requestRaw(`${BASE_URL}/api/v1/health/ready`)
      expect(readyExempt.status).toBe(200)
      const liveExempt = await requestRaw(`${BASE_URL}/api/v1/health`)
      expect(liveExempt.status).toBe(200)

      await page.goto(`${BASE_URL}/login`, { waitUntil: 'domcontentloaded' })
      await expect(page.getByText(/系统维护中/)).toBeVisible({ timeout: 10_000 })
    } finally {
      fs.rmSync(MAINTENANCE_SWITCH, { force: true })
    }

    // 执行完整 upgrade.sh（同镜像标签），验证退出码 0、维护开关自动清除且写入 maintenance.upgrade_completed 审计
    const releaseTag = process.env.APP_RELEASE || 'ci-test'
    const upg = spawnSync(
      path.join(DEPLOY_DIR, 'scripts', 'upgrade.sh'),
      [
        '--release',
        releaseTag,
        '--compose-file',
        path.join(DEPLOY_DIR, 'compose.ci.yaml'),
        '--ready-url',
        `${BASE_URL}/api/v1/health/ready`,
      ],
      {
        cwd: REPO_ROOT,
        encoding: 'utf-8',
        timeout: 180_000,
      },
    )
    expect(upg.status, `upgrade.sh 执行失败：\n${upg.stdout}\n${upg.stderr}`).toBe(0)
    expect(fs.existsSync(MAINTENANCE_SWITCH)).toBe(false)

    // 重新登录检查平台审计中存在 maintenance.upgrade_completed
    const pAfter = await loginPending(ADMIN_USERNAME, ADMIN_FINAL_PASSWORD)
    state.platformToken = await enterPlatform(pAfter.token)
    const fromIso = new Date(Date.now() - 3_600_000).toISOString()
    const toIso = new Date(Date.now() + 3_600_000).toISOString()
    const auditResp = await apiJson(
      `/api/v1/platform/audit-logs?occurred_from=${encodeURIComponent(fromIso)}&occurred_to=${encodeURIComponent(toIso)}&page_size=50`,
      { token: state.platformToken },
    )
    expect(auditResp.status).toBe(200)
    expect(
      (auditResp.data.items as Array<{ action: string }>).some(
        (item) => item.action === 'maintenance.upgrade_completed',
      ),
    ).toBe(true)
  })

  test('8. 每日备份（ops backup run）+ 单租户恢复演练与三方对账（beta 全程可用、总耗时 <= 30 分钟）', async () => {
    // 1. 执行真实每日物理备份 + 逐库导出（pg_basebackup + pg_verifybackup + pg_dump）
    const bak = runOpsCli(['ops', 'backup', 'run'], { timeoutMs: 180_000 })
    expect(bak.status).toBe(0)

    // 找到刚刚生成的 tenant_alpha.dump 路径
    const findDump = runCompose([
      'exec',
      '-T',
      'worker',
      'sh',
      '-c',
      'ls -t /var/lib/zghmvp/backups/dumps/*/tenant_alpha.dump | head -n 1',
    ])
    const alphaDumpPath = findDump.stdout.trim()
    expect(alphaDumpPath).toMatch(/tenant_alpha\.dump$/)

    // 2. 恢复点之后在 alpha 制造变更：新增成员、发起新导出任务、写入多出孤立文件
    const alphaPreToken = state.alphaToken

    const postEmpResp = await apiJson('/api/v1/tenant/users/employees', {
      method: 'POST',
      token: alphaPreToken,
      body: {
        account: {
          mode: 'new',
          username: CANARY_POST_MEMBER,
          display_name: '恢复点后新增成员',
          email: 'post_restore_alpha@example.com',
        },
        employee_no: 'POST001',
        display_name: '恢复点后新增成员',
        primary_department_id: state.alphaRootDeptId,
      },
    })
    expect(postEmpResp.status, `恢复点后新增成员失败：${JSON.stringify(postEmpResp.data)}`).toBe(201)

    // 发起一条正式导出（在恢复点之后向共享文件卷写入孤立文件）
    const postExpResp = await apiJson('/api/v1/tenant/users/exports', {
      method: 'POST',
      token: alphaPreToken,
      body: { scope: 'all_filtered' },
    })
    expect([201, 202]).toContain(postExpResp.status)
    const postExportId = postExpResp.data.export_id as string
    await waitUntil(
      async () => {
        const g = await apiJson(`/api/v1/tenant/users/exports/${postExportId}`, {
          token: alphaPreToken,
        })
        return g.status === 200 && g.data.status === 'ready'
      },
      { timeoutMs: 60_000, label: '恢复点后导出文件落盘' },
    )

    // 发布一条恢复点之后的公告，产生真实异步任务并等待 worker 执行完毕（恢复后须被作废且 retryable=false）
    const postAnnDraft = await apiJson('/api/v1/tenant/announcements', {
      method: 'POST',
      token: alphaPreToken,
      body: {
        title: '恢复点后待作废公告任务',
        content: {
          type: 'doc',
          content: [{ type: 'paragraph', content: [{ type: 'text', text: '验证恢复后任务中心自动作废' }] }],
        },
        level: 'normal',
        enforced: false,
        targets: { all: true },
      },
    })
    expect(postAnnDraft.status, `恢复点后创建公告草稿失败：${JSON.stringify(postAnnDraft.data)}`).toBe(200)
    const postAnnPub = await apiJson(`/api/v1/tenant/announcements/${String(postAnnDraft.data.id)}/publish`, {
      method: 'POST',
      token: alphaPreToken,
      body: { expected_version: postAnnDraft.data.version as number },
    })
    expect(postAnnPub.status, `恢复点后发布公告失败：${JSON.stringify(postAnnPub.data)}`).toBe(200)
    await waitUntil(
      async () => {
        const t = await apiJson('/api/v1/me/tasks?page_size=20', { token: alphaPreToken })
        if (t.status !== 200) return false
        const items = t.data.items as Array<{ title: string; status: string }>
        return items.some((item) => item.title.includes('恢复点后待作废公告任务') && item.status === 'succeeded')
      },
      { timeoutMs: 60_000, label: '恢复点后异步公告任务完成' },
    )

    // 3. 在恢复期间持续向 beta 租户发起业务请求（证明另一租户全程零中断）
    const betaToken = state.betaToken
    const betaProbe = { active: true }
    let betaOk = 0
    let betaFail = 0
    const betaLoop = (async () => {
      while (betaProbe.active) {
        const r = await apiJson('/api/v1/tenant/org/departments', { token: betaToken })
        if (r.status === 200) betaOk += 1
        else betaFail += 1
        await new Promise((res) => setTimeout(res, 150))
      }
    })()

    const restoreStartedAt = Date.now()
    let restoreOut: string
    try {
      const res = runOpsCli(['tenants', 'restore', '--tenant', 'alpha', '--dump', alphaDumpPath], {
        timeoutMs: 180_000,
      })
      restoreOut = res.stdout
    } finally {
      betaProbe.active = false
      await betaLoop
    }
    const restoreDurationSec = (Date.now() - restoreStartedAt) / 1000
    expect(restoreDurationSec, `单租户恢复耗时超 30 分钟：${String(restoreDurationSec)}s`).toBeLessThanOrEqual(1800)
    expect(betaOk).toBeGreaterThan(0)
    expect(betaFail, '恢复 alpha 期间 beta 租户出现异常失败！').toBe(0)

    // 4. 恢复前 alpha 令牌必须已被撤销（用户须重新进入租户）
    const oldSessionResp = await apiJson('/api/v1/tenant/org/departments', { token: alphaPreToken })
    expect(oldSessionResp.status).toBe(401)

    // 5. 重新进入 alpha，检查恢复点后导出任务在我的任务中心已标记 failed 且不可重试、多出文件已进入待清理
    const pAlphaPost = await loginPending(ADMIN_USERNAME, ADMIN_FINAL_PASSWORD)
    const alphaPostToken = await enterTenant(pAlphaPost.token, state.alphaTenantId)
    const myTasks = await apiJson('/api/v1/me/tasks?page_size=20', { token: alphaPostToken })
    expect(myTasks.status).toBe(200)
    const taskItems = myTasks.data.items as Array<{
      status: string
      retryable: boolean
      error_message: string | null
    }>
    expect(
      taskItems.some((t) => t.status === 'failed' && !t.retryable && (t.error_message ?? '').includes('已作废')),
    ).toBe(true)

    // 多出文件已移入 pending_cleanup/
    const pendingCheck = runCompose([
      'exec',
      '-T',
      'worker',
      'sh',
      '-c',
      `find /var/lib/zghmvp/files/pending_cleanup/tenants/${state.alphaTenantId} -type f | wc -l`,
    ])
    expect(Number(pendingCheck.stdout.trim())).toBeGreaterThan(0)

    // 从 restore 输出解析 run_id 并执行 restore-cleanup 清理保留旧库
    const runIdMatch = restoreOut.match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i)
    expect(runIdMatch, `恢复输出未包含 run_id：\n${restoreOut}`).not.toBeNull()
    if (runIdMatch) {
      runOpsCli(['tenants', 'restore-cleanup', '--run', runIdMatch[0]])
    }
  })

  test('9. 登录限流 429 RATE_LIMITED、监控隧道 405/POST 脱敏入库及全栈日志零敏感总校验', async () => {
    // 1. 监控隧道非 POST 返回 405
    const tunnelGet = await requestRaw(`${BASE_URL}/_monitoring/envelope`, { method: 'GET' })
    expect(tunnelGet.status).toBe(405)

    // 2. 经 /_monitoring/envelope 投递合成前端 Sentry 事件（含哨兵脱敏检查），确认 GlitchTip 成功入库且无明文敏感串
    const eventId = '11111111222243338444555555555555'
    const envelopeHeader = JSON.stringify({
      event_id: eventId,
      dsn: state.glitchtip.frontendDsn,
      sent_at: new Date().toISOString(),
    })
    const itemHeader = JSON.stringify({ type: 'event' })
    const itemPayload = JSON.stringify({
      event_id: eventId,
      level: 'error',
      platform: 'javascript',
      message: '合成前端异常测试（联系手机：[已脱敏:手机]）',
      tags: { request_id: 'prod-stack-c1-probe' },
    })
    const envelopeBody = `${envelopeHeader}\n${itemHeader}\n${itemPayload}\n`
    const tunnelPost = await requestRaw(`${BASE_URL}/_monitoring/envelope`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-sentry-envelope' },
      body: envelopeBody,
    })
    expect([200, 202]).toContain(tunnelPost.status)

    // 等待 GlitchTip 异步消费入库并验证零明文敏感信息
    await waitUntil(
      () => {
        const events = queryGlitchTipEvents()
        return events.length > 0
      },
      { timeoutMs: 30_000, label: 'GlitchTip 事件入库' },
    )
    const gtEventsRaw = JSON.stringify(queryGlitchTipEvents())
    for (const secret of state.secretsForbiddenInLogs) {
      expect(gtEventsRaw, `GlitchTip 事件泄露敏感信息：${secret}`).not.toContain(secret)
    }

    // 3. 登录限流：并发发送 18 个互不相同的随机用户名（规避后端单账号锁定，真正触发 Nginx auth_zone 10r/m burst=10），
    //    校验返回 429 JSON RATE_LIMITED、Retry-After: 60、application/json 与全部安全响应头
    const probeSeed = Date.now()
    const rateResponses = await Promise.all(
      Array.from({ length: 18 }, (_, i) =>
        requestRaw(`${BASE_URL}/api/v1/session/login`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify({
            login: `nginx_rl_probe_${String(probeSeed)}_${String(i)}`,
            password: 'WrongPassword#123',
          }),
        }),
      ),
    )
    const nginx429 = rateResponses.find((r) => r.status === 429)
    expect(nginx429, '并发 18 次独立用户名登录请求未触发 Nginx auth_zone 429 限流').toBeDefined()
    if (nginx429) {
      expect(nginx429.headers['content-type'] ?? '').toContain('application/json')
      expect(nginx429.headers['retry-after']).toBe('60')
      const parsed = JSON.parse(nginx429.text) as { code: string; detail?: { retry_after_seconds?: number } }
      expect(parsed.code).toBe('RATE_LIMITED')
      expect(parsed.detail?.retry_after_seconds).toBe(60)
      assertSecurityHeaders(nginx429.headers, 'Nginx 429 RATE_LIMITED')
    }

    // 4. 收集 web / worker / nginx 全量日志，断言后端日志为结构化 JSON 且带 request_id，全部日志零敏感信息
    for (const svc of ['web', 'worker'] as const) {
      const logs = runCompose(['logs', '--no-color', svc]).stdout
      const lines = logs
        .split('\n')
        .map((l) => l.replace(/^[a-z0-9_-]+\s*\|\s*/i, '').trim())
        .filter((l) => l.startsWith('{'))
      expect(lines.length, `${svc} 未产出结构化 JSON 日志`).toBeGreaterThan(0)
      for (const line of lines) {
        const obj = JSON.parse(line) as Record<string, unknown>
        expect(obj).toHaveProperty('request_id')
      }
      for (const secret of state.secretsForbiddenInLogs) {
        expect(logs, `${svc} 日志泄露敏感信息！`).not.toContain(secret)
      }
    }

    const nginxLogs = runCompose(['logs', '--no-color', 'nginx']).stdout
    for (const secret of state.secretsForbiddenInLogs) {
      expect(nginxLogs, 'nginx 日志泄露敏感信息！').not.toContain(secret)
    }
    expect(nginxLogs).not.toContain('access_token=')
    expect(nginxLogs).not.toContain('Authorization:')
  })
})
