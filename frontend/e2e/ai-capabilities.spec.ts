import { randomBytes } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import {
  expect,
  test as base,
  type APIRequestContext,
  type Browser,
  type BrowserContext,
  type Page,
} from '@playwright/test'
import { z } from 'zod'

import {
  isProcessGroupAlive,
  startFullstackEnv,
  type FullstackEnv,
  type OrgAuthGoldenSeedResult,
} from './support/fullstack-harness'
import { clickSidebarMenuLink, selectProOptionByValue, selectProOptionByText } from './support/ui-helpers'

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_ai',
        startWorker: true,
        startMockAiProvider: true,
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
const TENANT_ALPHA_CODE = `e2e_s6_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_s6_b_${RUN_TAG}`
const SCREENSHOTS_DIR = resolve(process.cwd(), 'e2e-diagnostics', 'ai-screenshots')
const MOCK_DUMMY_API_KEY = 'sk-e2e-mock-dummy-key-123456'

const PASSWORDS = {
  admin: `AdminS6!2026#${RUN_TAG}`,
  zhangMing: `ZhangMingS6!2026#${RUN_TAG}`,
  liHua: `LiHuaS6!2026#${RUN_TAG}`,
  zhaoLei: `ZhaoLeiS6!2026#${RUN_TAG}`,
  wangFang: `WangFangS6!2026#${RUN_TAG}`,
  chenJing: `ChenJingS6!2026#${RUN_TAG}`,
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
    viewport: { width: 1440, height: 900 },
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

// #262 接续空图提案的保存。两个账号均由临时测试库创建，协作者只有本部门范围。
async function acceptCodeRecipe(
  page: Page,
  browser: Browser,
  env: FullstackEnv,
  seed: OrgAuthGoldenSeedResult,
  token: string,
) {
  const api = `${env.backendURL}/api/v1/tenant`
  const headers = { Authorization: `Bearer ${token}` }
  const viewer = 'org_only_viewer'
  const users = await page.request.get(`${api}/users/employees?keyword=${viewer}`, { headers })
  const [employee] = (
    (await users.json()) as { items: { employee_id: string; primary_department: { department_id: string } }[] }
  ).items
  const role = await page.request.post(`${api}/roles`, {
    headers,
    data: {
      code: 'recipe_runner',
      name: '配方执行员',
      permission_codes: [
        'ai:assistant:use',
        'analysis:dataset:read',
        'analysis:canvas:read',
        'analysis:canvas:manage',
        'analysis:canvas:execute',
        'org:department:read',
      ],
      data_scope: { type: 'department' },
    },
  })
  expect(role.ok(), await role.text()).toBe(true)
  const assignment = await page.request.post(`${api}/roles/assignments`, {
    headers,
    data: {
      employee_id: employee.employee_id,
      role_id: ((await role.json()) as { role_id: string }).role_id,
      department_id: employee.primary_department.department_id,
    },
  })
  expect(assignment.ok(), await assignment.text()).toBe(true)
  const grants = [{ grantee_type: 'employee', grantee_id: employee.employee_id, access_level: 'read' }]
  const definition = { kind: 'departments' }
  const created = await page.request.post(`${api}/analysis/datasets`, {
    headers,
    data: { name: '代码验收部门', definition, grants },
  })
  expect(created.ok(), await created.text()).toBe(true)
  const dataset = ((await created.json()) as { id: string }).id
  await page.reload()
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  const library = page.getByRole('complementary', { name: '节点库' })
  const dialog = page.getByRole('dialog')
  const apply = dialog.getByRole('button', { name: '应用', exact: true })
  const save = dialog.getByRole('button', { name: '保存', exact: true })
  // 刷新会恢复上一份正式画布。代码配方需要独立新建，不能覆盖已经采用的提案。
  await expect(page.getByRole('heading', { name: '提案保存验证' })).toBeVisible()
  await button('新建').click()
  await expect(page).toHaveURL(/\/analysis\/canvas\/new$/)
  await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), '代码验收部门')
  await expect(dialog).toHaveCount(0)
  const before = readCaptureLines(requireValue(env.mockAiCapturePath, 'mockAiCapturePath')).length
  await library.getByRole('button', { name: 'SQL', exact: true }).click()
  await button('配置节点').click()
  await button('AI 起草').click()
  await button('按维度统计数量').click()
  const card = dialog.getByRole('region', { name: '画布改动提案' })
  await expect(card).toContainText('AI 起草·待确认', { timeout: 20000 })
  await expect(card).toContainText('SELECT name, count(*) FROM dataset GROUP BY name')
  await page.screenshot({ path: resolve(SCREENSHOTS_DIR, 'sql-assistant.png') })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect.poll(() => dialog.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true)
  await page.screenshot({ path: resolve(SCREENSHOTS_DIR, 'sql-assistant-narrow.png') })
  await page.setViewportSize({ width: 1440, height: 900 })
  await button('填入编辑器').click()
  await expect(card).toHaveCount(0)
  await apply.click()
  await expect(button('运行画布')).toBeDisabled()
  await button('保存画布').click()
  await dialog.getByLabel('画布名称').fill('协作代码配方')
  await dialog.getByText('设为分析配方').click()
  await expect(save).toBeDisabled()
  await dialog.getByText('已核对并确认以上 SQL').click()
  const saved = page.waitForResponse((r) => r.url().endsWith('/analysis/canvases') && r.request().method() === 'POST')
  await save.click()
  const recipe = ((await (await saved).json()) as { id: string }).id
  await expect(page.getByText('版本 1', { exact: true })).toBeVisible()
  const run = async () => {
    const result = page.waitForResponse((r) => r.url().endsWith('/execute'))
    await button('运行画布').click()
    const response = await result
    expect(response.status()).toBe(200)
    expect((await response.headerValue('content-type'))?.split(';')[0]).toBe('application/x-ndjson')
    const body = await response.text()
    expect(body.endsWith('\n')).toBe(true)
    const frames = body
      .slice(0, -1)
      .split('\n')
      .map((line): unknown => JSON.parse(line))
    const runId = z.uuid().parse((response.request().postDataJSON() as { run_id: unknown }).run_id)
    const address = z.object({ node_id: z.string(), port: z.string() })
    const done = z
      .object({
        type: z.literal('done'),
        run_id: z.literal(runId),
        candidate: z.literal(false),
        status: z.object({ run_id: z.literal(runId), state: z.literal('succeeded') }),
        ports: z.array(address).nonempty(),
      })
      .parse(frames.pop())
    const portFrame = z.object({
      type: z.literal('port'),
      run_id: z.literal(runId),
      node: address.extend({ rows: z.array(z.unknown()) }),
    })
    const nodes = frames.map((frame) => portFrame.parse(frame).node)
    expect(nodes.map(({ node_id, port }) => ({ node_id, port }))).toEqual(done.ports)
    return { nodes }
  }
  await run()
  await library.getByRole('button', { name: '公式', exact: true }).click()
  await button('配置节点').click()
  await button('AI 起草').click()
  await dialog.getByRole('textbox', { name: '起草指令' }).fill('将空值填零')
  await button('起草候选').click()
  await expect(card).toContainText('coalesce(metric_0, 0)', { timeout: 20000 })
  await button('填入编辑器').click()
  await expect(dialog.getByRole('textbox', { name: '公式' })).toHaveValue('coalesce(metric_0, 0)')
  await apply.click()
  await library.getByRole('button', { name: 'Python', exact: true }).click()
  await button('配置节点').click()
  await button('AI 起草').click()
  await button('将度量乘以二').click()
  await expect(card).toContainText('AI 起草·待确认', { timeout: 20000 })
  await expect(card).toContainText('metric_0')
  await button('填入编辑器').click()
  await expect(card).toHaveCount(0)
  await apply.click()
  await button('保存画布').click()
  await save.click()
  await expect(page.getByText('版本 2', { exact: true })).toBeVisible()
  await expect(button('运行画布')).toBeDisabled()
  await page.getByRole('button', { name: /核对并确认/ }).click()
  await button('确认代码').click()
  await expect(page.getByText('版本 3', { exact: true })).toBeVisible()
  const ownerResult = await run()
  expect(ownerResult.nodes.at(-1)?.rows.length).toBeGreaterThan(1)
  const formula = page.locator('.react-flow__node').filter({ hasText: '公式' })
  await expect(formula).toHaveAccessibleName(/calculated最高，为 /)
  const capture = readCaptureLines(requireValue(env.mockAiCapturePath, 'mockAiCapturePath')).slice(before).join('')
  expect(capture).toContain('analysis_draft_formula')
  expect(capture).toContain('analysis_draft_python')
  expect(capture).toContain('analysis_draft_sql')
  expect(capture).not.toMatch(/代码验收部门|协作代码配方|metric_0|SELECT name|department_name/)
  const url = `${api}/analysis/canvases/${recipe}`
  const shareItems = grants.map((g) => ({
    grantee_type: g.grantee_type,
    grantee_id: g.grantee_id,
    include_descendants: false,
    can_view: true,
    can_interact: true,
    can_run: true,
    can_edit: g.access_level === 'edit',
    can_export: true,
    can_reshare: false,
  }))
  expect(
    (
      await page.request.put(`${api}/analysis/internal-shares/canvas/${recipe}`, {
        headers,
        data: { expected_version: 3, items: shareItems },
      })
    ).ok(),
  ).toBe(true)
  const ctx = await openFreshContext(browser, env.baseURL)
  try {
    const peer = await ctx.newPage()
    const login = trackLatestAccessToken(peer)
    await loginAndCompleteFirstPasswordChange(peer, {
      username: viewer,
      initialPassword: requireValue(seed.initialPasswords[viewer], '协作者初始密码'),
      newPassword: `Canvas!Viewer26#${RUN_TAG}`,
    })
    await expect(peer.getByTestId('tenant-header-name')).toBeVisible()
    await clickSidebarMenuLink(peer, '租户工作区导航', '数据分析', '分析画布')
    await peer.getByRole('button', { name: '新建画布', exact: true }).click()
    await expect(
      peer.getByRole('complementary', { name: '节点库' }).getByRole('button', { name: 'Python' }),
    ).toHaveCount(0)
    const peerHeaders = { Authorization: `Bearer ${login.getToken()}` }
    const execute = () => peer.request.post(`${url}/execute`, { headers: peerHeaders, data: { version: 4 } })
    const result = await execute()
    expect(result.ok(), await result.text()).toBe(true)
    expect(((await result.json()) as { nodes: { rows: unknown[] }[] }).nodes.at(-1)?.rows).toHaveLength(1)
    const revoke = await page.request.post(`${api}/analysis/datasets`, {
      headers,
      data: { id: dataset, version: 1, name: '代码验收部门', definition, grants: [] },
    })
    expect(revoke.ok(), await revoke.text()).toBe(true)
    expect((await execute()).status()).toBe(403)
  } finally {
    await ctx.close()
  }
}

async function loginWithPassword(page: Page, username: string, password: string): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
  await page.getByPlaceholder('请输入用户名或邮箱').fill(username)
  await page.getByPlaceholder('请输入密码').fill(password)
  await page.getByRole('button', { name: '登录' }).click()
  await expect(page).not.toHaveURL(/\/login$/, { timeout: 15_000 })
}

async function loginSingleTenantUser(page: Page, username: string, password: string): Promise<void> {
  await loginWithPassword(page, username, password)
  await expect(page.getByTestId('tenant-header-name')).toBeVisible({ timeout: 15_000 })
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

async function checkAnalysisPromptOptions(page: Page, workspace: 'platform' | 'tenant'): Promise<void> {
  const trigger = page.getByTestId(`${workspace}-route-prompt-analysis_chat`)
  await expect(trigger).toContainText('v6')
  await trigger.click()
  for (const version of ['v1', 'v2']) {
    await expect(page.getByRole('option', { name: `${version} · 不支持代码起草与自主规划` })).toBeDisabled()
  }
  await expect(page.getByRole('option', { name: 'v3 · 不支持自主规划' })).toBeDisabled()
  await expect(page.getByRole('option', { name: 'v4 · 不支持自然语言条件提案' })).toBeDisabled()
  await expect(page.getByRole('option', { name: /^v5/ })).toBeEnabled()
  await expect(page.getByRole('option', { name: /^v6/ })).toBeEnabled()
  await page.screenshot({ path: resolve(SCREENSHOTS_DIR, `${workspace}-analysis-prompt.png`) })
  await page.keyboard.press('Escape')
  await expect(trigger).toContainText('v6')
}

async function openAiSidebarIfClosed(page: Page): Promise<void> {
  const sidebar = page.getByTestId('ai-assistant-sidebar')
  if (!(await sidebar.isVisible())) {
    await page.getByTestId('ai-assistant-toggle-btn').click()
    await expect(sidebar).toBeVisible()
  }
}

async function sendAiChatMessage(page: Page, text: string): Promise<void> {
  await openAiSidebarIfClosed(page)
  const input = page.getByTestId('ai-sender-input')
  await expect(input).toBeEnabled()
  await input.fill(text)
  await page.getByTestId('ai-sender-submit-btn').click()
}

function requireValue<T>(value: T | null | undefined, label: string): T {
  if (value === null || value === undefined || value === '') {
    throw new Error(`预期非空值：${label}`)
  }
  return value
}

function readCaptureLines(capturePath: string): string[] {
  if (!existsSync(capturePath)) {
    return []
  }
  const content = readFileSync(capturePath, 'utf-8')
  return content
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
}

function assertCaptureSliceScrubbed(lines: readonly string[], forbiddenSubstrings: readonly string[] = []): void {
  const rawPhones = ['13800138001', '13800138002', '13800138003', '13900139004']
  const maskedPhoneRe = /1\d{2}\*{4}\d{4}/
  for (const line of lines) {
    // 每行必须是合法 JSON
    expect(() => {
      JSON.parse(line)
    }).not.toThrow()
    for (const phone of rawPhones) {
      expect(line, `AI 外发请求体不得包含明文手机号 ${phone}`).not.toContain(phone)
    }
    expect(line, 'AI 外发请求体不得包含脱敏手机号').not.toMatch(maskedPhoneRe)
    for (const forbidden of forbiddenSubstrings) {
      expect(line, `AI 外发请求体不得包含越权数据 ${forbidden}`).not.toContain(forbidden)
    }
  }
}

async function createTenantDraftAnnouncement(
  request: APIRequestContext,
  backendURL: string,
  token: string,
  input: {
    title: string
    summary?: string
    level?: 'normal' | 'important' | 'urgent'
    enforced?: boolean
    minReadSeconds?: number
    targets?: Record<string, unknown>
  },
): Promise<{ id: string; version: number; title: string }> {
  const resp = await request.post(`${backendURL}/api/v1/tenant/announcements`, {
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    data: {
      title: input.title,
      summary: input.summary ?? 'E2E 初始草稿摘要',
      content: {
        type: 'doc',
        content: [{ type: 'paragraph', content: [{ type: 'text', text: 'E2E 初始草稿正文内容。' }] }],
      },
      level: input.level ?? 'normal',
      enforced: input.enforced ?? false,
      min_read_seconds: input.minReadSeconds ?? 0,
      targets: input.targets ?? { all: true, departments: [], roles: [], groups: [], employees: [] },
      pinned: false,
    },
  })
  expect(resp.status()).toBe(200)
  return (await resp.json()) as { id: string; version: number; title: string }
}

async function publishEnforcedUrgentAnnouncement(
  request: APIRequestContext,
  backendURL: string,
  adminToken: string,
  input: { title: string; minReadSeconds: number; employeeIds?: string[] },
): Promise<{ announcementId: string; versionId: string }> {
  const targets =
    input.employeeIds && input.employeeIds.length > 0
      ? { all: false, departments: [], roles: [], groups: [], employees: input.employeeIds }
      : { all: true, departments: [], roles: [], groups: [], employees: [] }
  const draft = await createTenantDraftAnnouncement(request, backendURL, adminToken, {
    title: input.title,
    summary: 'AI 强制公告门禁拦截验收',
    level: 'urgent',
    enforced: true,
    minReadSeconds: input.minReadSeconds,
    targets,
  })

  const pubResp = await request.post(`${backendURL}/api/v1/tenant/announcements/${draft.id}/publish`, {
    headers: { Authorization: `Bearer ${adminToken}`, 'Content-Type': 'application/json' },
    data: { expected_version: draft.version },
  })
  expect(pubResp.status()).toBe(200)
  const published = (await pubResp.json()) as { version_id: string }

  await expect
    .poll(
      async () => {
        const detailResp = await request.get(`${backendURL}/api/v1/tenant/announcements/${draft.id}`, {
          headers: { Authorization: `Bearer ${adminToken}` },
        })
        if (detailResp.status() !== 200) {
          return 'error'
        }
        const detail = (await detailResp.json()) as { versions: Array<{ version_id: string; status: string }> }
        return detail.versions.find((v) => v.version_id === published.version_id)?.status ?? 'missing'
      },
      { timeout: 20_000 },
    )
    .toBe('active')

  return { announcementId: draft.id, versionId: published.version_id }
}

async function completeUrgentOverlayAck(page: Page): Promise<void> {
  const overlay = page.getByTestId('urgent-overlay-dialog')
  await expect(overlay).toBeVisible({ timeout: 15_000 })
  const ackBtn = page.getByTestId('urgent-overlay-confirm-btn')
  await expect(ackBtn).toBeEnabled({ timeout: 15_000 })
  await ackBtn.click()
  await expect(overlay).toBeHidden({ timeout: 10_000 })
}

test.describe
  .serial('AI 能力全栈端到端验收（#127 / G1：黄金样表四出口、ADR 0008 双卡确认、切租户失效、强制公告拦截、主备切换与页面 AI）', () => {
  let seed!: OrgAuthGoldenSeedResult
  let adminPlatformToken = ''
  let adminAlphaToken = ''
  let scenario2ConversationId = ''
  const analysisConversationIds = new Set<string>()

  test('00a. 配置 6 场景默认路由，验证分析问答主备切换与历史', async ({ browser, fullstack }) => {
    test.setTimeout(360_000)
    expect(isProcessGroupAlive(fullstack.backendPid)).toBe(true)
    expect(isProcessGroupAlive(fullstack.workerPid)).toBe(true)
    expect(isProcessGroupAlive(fullstack.mockAiProviderPid)).toBe(true)
    expect(fullstack.mockAiProviderURL).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/)

    seed = await fullstack.seedOrgAuthGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })

    // 1. admin 首次改密并进入平台端 /platform/ai-providers
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await adminCtx.newPage()
      const tokenTracker = trackLatestAccessToken(page)

      await loginAndCompleteFirstPasswordChange(page, {
        username: seed.adminUsername,
        initialPassword: requireValue(seed.initialPasswords[seed.adminUsername], 'admin 初始密码'),
        newPassword: PASSWORDS.admin,
      })
      await enterPlatformFromSelectTenant(page)
      const errors = trackConsoleAndPageErrors(page)
      adminPlatformToken = tokenTracker.getToken()
      expect(adminPlatformToken).toBeTruthy()

      // 平台端严禁挂载全局 AI 助手侧栏与按钮
      await expect(page.getByTestId('ai-assistant-toggle-btn')).toHaveCount(0)
      await expect(page.getByTestId('ai-assistant-sidebar')).toHaveCount(0)

      // 导航至平台 AI 供应商配置页
      await clickSidebarMenuLink(page, '平台管理导航', '系统与 AI 配置', 'AI 供应商')
      await expect(page).toHaveURL(/\/platform\/ai-providers$/)
      await expect(page.getByTestId('platform-ai-providers-page')).toBeVisible()

      // 核对正式核准供应商只读固定地址与开发环境 dev_local 配置卡片
      const dsCard = page.getByTestId('platform-ai-provider-card-deepseek')
      await expect(dsCard).toContainText('https://api.deepseek.com')
      const devCard = page.getByTestId('platform-ai-provider-card-dev_local')
      await expect(devCard).toBeVisible()

      // 启用 dev_local、填写本地模拟供应商 URL 与虚构测试密钥（绝不读取 .env.local）
      await devCard.getByText('已停用').click()
      await expect(devCard).toContainText('已启用')
      const mockProviderUrl = requireValue(fullstack.mockAiProviderURL, 'mockAiProviderURL')
      await page.getByTestId('provider-dev-url-dev_local').fill(`${mockProviderUrl}/v1`)
      const keyInput = page.getByTestId('provider-key-input-dev_local')
      await expect(keyInput).toHaveAttribute('type', 'password')
      await keyInput.fill(MOCK_DUMMY_API_KEY)
      await page.getByTestId('provider-save-btn-dev_local').click()

      await expect(devCard).toContainText('已配置 ••••3456')
      await expect(keyInput).toHaveValue('')

      // 新增主用与备用两个模拟模型：mock-chat / mock-backup
      for (const modelSpec of [
        { name: 'mock-chat', display: '本地模拟主用模型' },
        { name: 'mock-backup', display: '本地模拟备用模型' },
      ]) {
        await page.getByTestId('platform-add-model-btn').click()
        await selectProOptionByValue(page, page.getByTestId('model-modal-provider'), 'dev_local')
        await page.getByTestId('model-modal-name').fill(modelSpec.name)
        await page.getByTestId('model-modal-display-name').fill(modelSpec.display)
        await page.getByTestId('model-modal-submit-btn').click()
        await expect(page.getByTestId('model-modal-submit-btn')).toBeHidden()
      }

      // 安全连接测试：仅显示结果标签与毫秒耗时，绝不回显原始上游响应正文
      await page.getByTestId('provider-test-btn-dev_local').click()
      const testRes = page.getByTestId('provider-test-result-dev_local')
      await expect(testRes).toContainText('连接成功')
      await expect(testRes).toContainText(/\d+\s*ms/)

      // 配置 6 个 AI 场景默认路由（primary=mock-chat, backup=mock-backup）并检查只读提示词抽屉
      await page.getByRole('tab', { name: '场景默认路由' }).click()
      const providersResp = await page.request.get(`${fullstack.backendURL}/api/v1/platform/ai/providers`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}` },
      })
      expect(providersResp.status()).toBe(200)
      const providersJson = (await providersResp.json()) as {
        items: Array<{ provider_code: string; models: Array<{ model_id: string; model_name: string }> }>
      }
      const devModels = providersJson.items.find((p) => p.provider_code === 'dev_local')?.models ?? []
      const primaryModelId = requireValue(
        devModels.find((m) => m.model_name === 'mock-chat')?.model_id,
        'primaryModelId',
      )
      const backupModelId = requireValue(
        devModels.find((m) => m.model_name === 'mock-backup')?.model_id,
        'backupModelId',
      )

      for (const scene of [
        'assistant_chat',
        'analysis_chat',
        'list_filter',
        'record_summary',
        'form_fill',
        'announcement_draft',
      ]) {
        await selectProOptionByValue(page, page.getByTestId(`platform-route-primary-${scene}`), primaryModelId)
        await selectProOptionByValue(page, page.getByTestId(`platform-route-backup-${scene}`), backupModelId)
        await page.getByTestId(`platform-route-save-${scene}`).click()
        await expect(page.getByTestId(`platform-scene-route-${scene}`)).toContainText('已保存默认路由')
      }

      await checkAnalysisPromptOptions(page, 'platform')
      await page.getByTestId('platform-view-prompt-assistant_chat').click()
      await expect(page.getByTestId('prompt-readonly-content')).toBeVisible()
      await expect(page.getByRole('button', { name: /编辑提示词|发布提示词/ })).toHaveCount(0)
      await page.getByRole('button', { name: '关闭' }).click()

      // 将 E2E 套餐的单用户每分钟 AI 请求上限调高至 120，避免 6 个连续验收场景高速执行时触发默认 10 RPM 限流
      const plansResp = await page.request.get(`${fullstack.backendURL}/api/v1/platform/plans`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}` },
      })
      expect(plansResp.status()).toBe(200)
      const plansJson = (await plansResp.json()) as { items: Array<{ plan_id: string }> }
      const basicPlanId = requireValue(plansJson.items[0]?.plan_id, 'basicPlanId')
      const planDetailResp = await page.request.get(`${fullstack.backendURL}/api/v1/platform/plans/${basicPlanId}`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}` },
      })
      expect(planDetailResp.status()).toBe(200)
      const planDetail = (await planDetailResp.json()) as {
        name: string
        version: number
        permission_codes: string[]
        quotas: {
          max_users: number
          storage_quota_gb: number
          max_concurrent_tasks: number
          ai_monthly_token_quota: number
          ai_requests_per_user_per_minute: number
        }
      }
      const raiseRpmResp = await page.request.put(`${fullstack.backendURL}/api/v1/platform/plans/${basicPlanId}`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}`, 'Content-Type': 'application/json' },
        data: {
          name: planDetail.name,
          permission_codes: planDetail.permission_codes,
          quotas: { ...planDetail.quotas, ai_requests_per_user_per_minute: 120 },
          version: planDetail.version,
        },
      })
      expect(raiseRpmResp.status()).toBe(200)

      // 切换进入租户 Alpha 拿到 adminAlphaToken 供后续场景复用
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.alphaName) }).click()
      await expect(page.getByTestId('tenant-header-name')).toContainText(seed.alphaName)
      adminAlphaToken = tokenTracker.getToken()
      expect(adminAlphaToken).toBeTruthy()
      // 按 ADR 0024 Q16：分析对话外发前需先为本租户持久化授予主备模型的逐模型数据访问档位（默认 NONE）
      const alphaSettingsResp = await page.request.get(`${fullstack.backendURL}/api/v1/tenant/settings`, {
        headers: { Authorization: `Bearer ${adminAlphaToken}` },
      })
      expect(alphaSettingsResp.status()).toBe(200)
      const alphaSettingsJson = (await alphaSettingsResp.json()) as { config_version: number }
      const alphaGrantResp = await page.request.put(`${fullstack.backendURL}/api/v1/tenant/settings`, {
        headers: {
          Authorization: `Bearer ${adminAlphaToken}`,
          'Content-Type': 'application/json',
          'X-Requested-With': 'XMLHttpRequest',
        },
        data: {
          expected_version: alphaSettingsJson.config_version,
          changes: [
            {
              key: 'analysis.model_tier_grants',
              action: 'set',
              value: JSON.stringify({ [primaryModelId]: 'summary', [backupModelId]: 'summary' }),
            },
          ],
        },
      })
      expect(alphaGrantResp.status(), await alphaGrantResp.text()).toBe(200)
      await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '分析画布')
      await page.getByRole('button', { name: '新建画布', exact: true }).click()
      const panel = page.getByRole('region', { name: '分析对话' })
      if (!(await panel.isVisible())) {
        await page.getByRole('button', { name: '分析对话' }).click()
      }
      // 仅记录本页实际发送过消息的会话，供后续清理时逐条核对归属。
      page.on('request', (request) => {
        const match = request.url().match(/\/tenant\/ai\/analysis\/conversations\/([a-f0-9-]+)\/chat$/)
        if (request.method() === 'POST' && match?.[1]) analysisConversationIds.add(match[1])
      })
      await panel.getByRole('button', { name: '支持哪些节点类型' }).click()
      const capture = requireValue(fullstack.mockAiCapturePath, 'mockAiCapturePath')
      const before = readCaptureLines(capture).length
      const failPrimary = await page.request.post(`${mockProviderUrl}/__mock/fail-next`, { data: { mode: '429' } })
      expect(failPrimary.ok()).toBe(true)
      await panel.getByTestId('ai-sender-input').press('Enter')
      await expect(panel.getByRole('log')).toContainText('分组汇总')
      await expect(panel.getByRole('log')).toContainText('图表展示')
      const historyTrigger = panel.getByRole('button', { name: /分析会话历史/ })
      await expect(historyTrigger).toContainText('支持哪些节点类型')
      const indicator = await historyTrigger.locator('.select__indicator').boundingBox()
      const value = await historyTrigger.locator('.select__value').boundingBox()
      if (!value || !indicator) throw new Error('分析会话标题或下拉箭头不可见')
      expect(value.x + value.width).toBeLessThanOrEqual(indicator.x)
      const attempts = readCaptureLines(capture).slice(before)
      expect(attempts).toHaveLength(3)
      expect(attempts[0]).toContain('mock-chat')
      expect(attempts[1]).toContain('mock-backup')
      expect(attempts[0].replace('mock-chat', 'mock-backup')).toEqual(attempts[1])
      expect(attempts.join('')).not.toMatch(/支持哪些节点类型|employee_search|announcement_update_draft/)
      await panel.getByRole('button', { name: '新对话', exact: true }).click()
      await expect(panel.getByRole('log')).not.toContainText('分组汇总')
      await panel.getByRole('button', { name: /分析会话历史/ }).click()
      const historyOption = page.getByRole('option', { name: /支持哪些节点类型/ })
      await expect(historyOption).toContainText(/\d{2}:\d{2}/)
      await historyOption.click()
      await expect(panel.getByRole('log')).toContainText('分组汇总')

      const created = await page.request.post(`${fullstack.backendURL}/api/v1/tenant/analysis/datasets`, {
        headers: { Authorization: `Bearer ${adminAlphaToken}` },
        data: { name: '员工提案样例', definition: { kind: 'employees' } },
      })
      expect(created.status()).toBe(200)
      await page.reload()
      if (!(await panel.isVisible())) {
        await page.getByRole('button', { name: '分析对话' }).click()
      }
      await panel.getByRole('button', { name: /分析会话历史/ }).click()
      await page.getByRole('option', { name: /支持哪些节点类型/ }).click()
      await expect(panel.getByRole('log')).toContainText('分组汇总')
      const question = '按部门统计人数并画柱状图'
      const card = panel.getByRole('region', { name: '画布改动提案' })
      const graph = page.getByRole('region', { name: '分析计划' })
      const baseline = readCaptureLines(capture).length
      await expect(
        page.getByRole('complementary', { name: '节点库' }).getByRole('button', { name: /读取数据集/ }),
      ).toBeEnabled()
      await panel.getByTestId('ai-sender-input').fill(question)
      expect((await page.request.post(`${mockProviderUrl}/__mock/fail-next`, { data: { mode: '429' } })).ok()).toBe(
        true,
      )
      await panel.getByTestId('ai-sender-input').press('Enter')
      await expect(card).toContainText('候选结构 · 3 个节点 · 2 条连线', { timeout: 20000 })
      const proposalRequests = readCaptureLines(capture).slice(baseline)
      expect(proposalRequests).toHaveLength(3)
      expect(proposalRequests[0].replace('mock-chat', 'mock-backup')).toEqual(proposalRequests[1])
      expect(proposalRequests.join('')).toContain('analysis_propose')
      expect(proposalRequests.join('')).not.toMatch(
        /员工提案样例|按部门统计人数|department_name|employee_no|dataset_id/,
      )
      await card.getByRole('button', { name: '查看差异' }).click()
      await expect(graph.locator('.react-flow__node')).toHaveCount(3)
      await expect(graph.locator('.react-flow__node').first()).toContainText('新增')
      await expect(page.getByRole('button', { name: '撤销', exact: true })).toBeDisabled()
      for (const width of [1440, 1080]) {
        await page.setViewportSize({ width, height: 900 })
        if (width === 1080) await page.getByRole('button', { name: '切换至暗色模式' }).click()
        await expect
          .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
          .toBe(true)
        await page.screenshot({ path: resolve(SCREENSHOTS_DIR, `proposal-${String(width)}.png`), fullPage: true })
      }
      await page.getByRole('button', { name: '切换至亮色模式' }).click()
      await page.setViewportSize({ width: 1440, height: 900 })
      await card.getByRole('button', { name: '暂存此方案' }).click()
      await expect(graph).toContainText('暂存方案对比')
      await card.getByRole('button', { name: '应用到草稿' }).click()
      await expect(panel).toContainText('已应用到工作副本（未覆盖正式版）')
      await page.getByRole('button', { name: '撤销', exact: true }).click()
      await expect(graph).toContainText('从一个数据集开始分析')
      await graph.getByRole('button', { name: '对比暂存方案' }).click()
      await expect(graph.locator('.react-flow__node')).toHaveCount(3)
      await graph.getByRole('button', { name: '返回草稿' }).click()
      await panel.getByTestId('ai-sender-input').fill(question)
      await panel.getByTestId('ai-sender-input').press('Enter')
      await expect(card).toBeVisible({ timeout: 20000 })
      const library = page.getByRole('complementary', { name: '节点库' })
      await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), '员工提案样例')
      await expect(page.getByRole('dialog')).toHaveCount(0)
      await expect(panel).toContainText('上游已变更，提案已过期，请重新生成')
      await expect(panel.getByRole('button', { name: '应用到草稿' })).toBeDisabled()
      await expect(graph.locator('.react-flow__node')).toHaveCount(1)

      // 回到空图再生成一次。核对浏览器往返后的候选摘要，之前撤销的提案不能关联这次保存。
      await page.getByRole('button', { name: '撤销', exact: true }).click()
      await expect(graph).toContainText('从一个数据集开始分析')
      await panel.getByTestId('ai-sender-input').fill(question)
      await panel.getByTestId('ai-sender-input').press('Enter')
      await expect(card).toBeVisible({ timeout: 20000 })
      const receipt = page.waitForResponse(
        (response) =>
          response.url().includes('/analysis/proposals/') &&
          response.request().method() === 'POST' &&
          (response.request().postDataJSON() as { action: string }).action === 'applied_local',
      )
      await card.getByRole('button', { name: '应用到草稿' }).click()
      const applied = await receipt
      const decision = (await applied.json()) as { state: string; proposal_id: string }
      expect(decision.state).toBe('applied_local')
      await page.getByRole('button', { name: '保存画布', exact: true }).click()
      const dialog = page.getByRole('dialog')
      await dialog.getByLabel('画布名称').fill('提案保存验证')
      const saved = page.waitForResponse(
        (response) => response.url().endsWith('/analysis/canvases') && response.request().method() === 'POST',
      )
      await dialog.getByRole('button', { name: '保存', exact: true }).click()
      const canvas = (await (await saved).json()) as { id: string; version: number }
      expect(canvas.version).toBe(1)
      await expect(page).toHaveURL(new RegExp(`/analysis/canvas/${canvas.id}$`))
      const persisted = await fullstack.inspectAiConversationState({
        tenantCode: TENANT_ALPHA_CODE,
        conversationId: requireValue(applied.url().split('/').at(-1), '分析会话编号'),
      })
      expect(persisted.savedProposals).toEqual([
        { proposal_id: decision.proposal_id, canvas_id: canvas.id, version: canvas.version },
      ])
      expect(analysisConversationIds.size).toBe(1)
      await acceptCodeRecipe(page, browser, fullstack, seed, adminAlphaToken)
      // SQL、公式和 Python 的节点助手各自创建独立会话。
      expect(analysisConversationIds.size).toBe(4)

      expect(errors.pageErrors).toEqual([])
      expect(errors.consoleErrors).toEqual([])
    } finally {
      await adminCtx.close()
    }
  })

  test('00b. 初始化黄金样表的五名测试用户', async ({ browser, fullstack }) => {
    test.setTimeout(120_000)
    // 每个主体只做一次，后续直接密码登录。
    const subjects: Array<{ username: string; newPassword: string }> = [
      { username: 'zhang_ming', newPassword: PASSWORDS.zhangMing },
      { username: 'li_hua', newPassword: PASSWORDS.liHua },
      { username: 'zhao_lei', newPassword: PASSWORDS.zhaoLei },
      { username: 'wang_fang', newPassword: PASSWORDS.wangFang },
      { username: 'chen_jing', newPassword: PASSWORDS.chenJing },
    ]
    for (const subj of subjects) {
      const ctx = await openFreshContext(browser, fullstack.baseURL)
      try {
        const page = await ctx.newPage()
        await loginAndCompleteFirstPasswordChange(page, {
          username: subj.username,
          initialPassword: requireValue(seed.initialPasswords[subj.username], `${subj.username} 初始密码`),
          newPassword: subj.newPassword,
        })
        await expect(page).not.toHaveURL(/\/change-password$/)
      } finally {
        await ctx.close()
      }
    }
  })

  test('01. 黄金样表四出口一致性（张明/李华/赵磊委托前后/陈静双租户）+ mock_ai_provider --capture JSONL 全量外发审计', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(150_000)
    const capturePath = requireValue(fullstack.mockAiCapturePath, 'mockAiCapturePath')
    const captureStartCount = readCaptureLines(capturePath).length

    // 1A. 张明：销售一部明文 / 销售二部脱敏 / 财务部不可见；AI 助手与 <AiSummary> 均遵循同一数据范围与外发脱敏
    const zmCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await zmCtx.newPage()
      await loginSingleTenantUser(page, 'zhang_ming', PASSWORDS.zhangMing)
      await page.goto('/system/users')
      await expect(page.getByText('员工甲一')).toBeVisible()
      await expect(page.getByText('13800138001')).toBeVisible()
      await expect(page.getByText('员工甲二')).toBeVisible()
      await expect(page.getByText('138****8002')).toBeVisible()
      await expect(page.getByText('员工甲三')).toHaveCount(0)

      const beforeZmLines = readCaptureLines(capturePath).length
      await sendAiChatMessage(page, '【模拟:查员工】请列出我可见的全部员工')
      await expect(page.getByTestId('ai-thought-chain')).toContainText('查询员工列表')
      const assistantMsg = page.getByTestId('ai-assistant-message').last()
      await expect(assistantMsg).toContainText('员工甲一')
      await expect(assistantMsg).toContainText('员工甲二')
      await expect(assistantMsg).not.toContainText('员工甲三')

      // 页面内 <AiSummary> 同样严禁包含手机号
      await page.getByTestId('ai-summary-trigger-users.employees').click()
      const summaryDialog = page.getByTestId('ai-summary-dialog-users.employees')
      await expect(summaryDialog).toContainText('已按字段策略与外发清单处理')
      await expect(page.getByTestId('ai-summary-content-users.employees')).toContainText('受限记录摘要')
      await summaryDialog.getByRole('button', { name: '关闭' }).click()

      const zmCapture = readCaptureLines(capturePath).slice(beforeZmLines)
      expect(zmCapture.length).toBeGreaterThan(0)
      assertCaptureSliceScrubbed(zmCapture, ['员工甲三', 'golden_r3'])
    } finally {
      await zmCtx.close()
    }

    // 1B. 李华：同域拒绝导出 + 拒绝手机号明文 -> 列表脱敏、导出 403、AI 助手仅见 R1 且外发无任何手机号
    const lhCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await lhCtx.newPage()
      const lhTokenTracker = trackLatestAccessToken(page)
      await loginSingleTenantUser(page, 'li_hua', PASSWORDS.liHua)
      await page.goto('/system/users')
      await expect(page.getByText('员工甲一')).toBeVisible()
      await expect(page.getByText('138****8001')).toBeVisible()
      await expect(page.getByText('13800138001')).toHaveCount(0)
      await expect(page.getByText('员工甲二')).toHaveCount(0)

      // 后端导出出口返回 403 PERMISSION_DENIED
      const lhToken = lhTokenTracker.getToken()
      const exportResp = await page.request.post(`${fullstack.backendURL}/api/v1/tenant/users/exports`, {
        headers: { Authorization: `Bearer ${lhToken}`, 'Content-Type': 'application/json' },
        data: { scope: 'current_page', query: { page: 1, page_size: 20 } },
      })
      expect(exportResp.status()).toBe(403)

      const beforeLhLines = readCaptureLines(capturePath).length
      await sendAiChatMessage(page, '【模拟:查员工】李华查询员工')
      const assistantMsg = page.getByTestId('ai-assistant-message').last()
      await expect(assistantMsg).toContainText('员工甲一')
      await expect(assistantMsg).not.toContainText('员工甲二')
      await expect(assistantMsg).not.toContainText('员工甲三')

      const lhCapture = readCaptureLines(capturePath).slice(beforeLhLines)
      assertCaptureSliceScrubbed(lhCapture, ['员工甲二', '员工甲三'])
    } finally {
      await lhCtx.close()
    }

    // 1C. 赵磊 + 王芳委托生命周期：委托前不见 R1 -> 委托生效见 R1 -> 撤销委托后立即可见性收回且外发绝无 R1
    const wfCtx = await openFreshContext(browser, fullstack.baseURL)
    const zlCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const wfPage = await wfCtx.newPage()
      const wfTokenTracker = trackLatestAccessToken(wfPage)
      await loginSingleTenantUser(wfPage, 'wang_fang', PASSWORDS.wangFang)
      await wfPage.goto('/system/users')
      await expect(wfPage.getByText('员工甲一')).toBeVisible()
      const wfToken = wfTokenTracker.getToken()

      const zlPage = await zlCtx.newPage()
      await loginSingleTenantUser(zlPage, 'zhao_lei', PASSWORDS.zhaoLei)
      await zlPage.goto('/system/users')
      await expect(zlPage.getByText('员工甲二')).toBeVisible()
      await expect(zlPage.getByText('员工甲一')).toHaveCount(0)

      // 委托前 AI 查询仅见员工甲二，不见员工甲一
      await sendAiChatMessage(zlPage, '【模拟:查员工】委托前查询')
      await expect(zlPage.getByTestId('ai-assistant-message').last()).toContainText('员工甲二')
      await expect(zlPage.getByTestId('ai-assistant-message').last()).not.toContainText('员工甲一')

      // 查询赵磊的 employee_id 并由王芳创建有效委托
      const empListResp = await wfPage.request.get(
        `${fullstack.backendURL}/api/v1/tenant/users/employees?keyword=zhao_lei&page_size=10`,
        { headers: { Authorization: `Bearer ${wfToken}` } },
      )
      expect(empListResp.status()).toBe(200)
      const empListJson = (await empListResp.json()) as {
        items: Array<{ employee_id: string; username: string }>
      }
      const zhaoLeiEmpId = empListJson.items.find((i) => i.username === 'zhao_lei')?.employee_id
      expect(zhaoLeiEmpId).toBeTruthy()

      const createDelResp = await wfPage.request.post(`${fullstack.backendURL}/api/v1/tenant/me/delegations`, {
        headers: { Authorization: `Bearer ${wfToken}`, 'Content-Type': 'application/json' },
        data: {
          delegatee_employee_id: zhaoLeiEmpId,
          permission_codes: ['user:employee:read'],
          ends_at: new Date(Date.now() + 3600_000).toISOString(),
          reason: 'AI E2E 委托可见范围联动验收',
        },
      })
      expect(createDelResp.status()).toBe(201)
      const createdDel = (await createDelResp.json()) as { delegation_id: string; version: number }

      // 委托生效后：列表与 AI 助手均立即看到员工甲一
      await zlPage.reload()
      await expect(zlPage.getByText('员工甲一')).toBeVisible()
      await openAiSidebarIfClosed(zlPage)
      await zlPage.getByTestId('ai-new-conversation-btn').click()
      await sendAiChatMessage(zlPage, '【模拟:查员工】委托生效后查询')
      await expect(zlPage.getByTestId('ai-assistant-message').last()).toContainText('员工甲一')

      // 撤销委托后：列表与 AI 助手均立即收回员工甲一，且外发请求体绝不含 R1
      const revokeDelResp = await wfPage.request.post(
        `${fullstack.backendURL}/api/v1/tenant/me/delegations/${createdDel.delegation_id}/revoke`,
        {
          headers: { Authorization: `Bearer ${wfToken}`, 'Content-Type': 'application/json' },
          data: { version: createdDel.version, reason: 'E2E 验证撤回立即收回' },
        },
      )
      expect(revokeDelResp.status()).toBe(200)

      await zlPage.reload()
      await expect(zlPage.getByText('员工甲一')).toHaveCount(0)
      const beforeRevokedCapture = readCaptureLines(capturePath).length
      await openAiSidebarIfClosed(zlPage)
      await zlPage.getByTestId('ai-new-conversation-btn').click()
      await sendAiChatMessage(zlPage, '【模拟:查员工】委托撤回后查询')
      await expect(zlPage.getByTestId('ai-assistant-message').last()).toContainText('员工甲二')
      await expect(zlPage.getByTestId('ai-assistant-message').last()).not.toContainText('员工甲一')

      const afterRevokedCapture = readCaptureLines(capturePath).slice(beforeRevokedCapture)
      assertCaptureSliceScrubbed(afterRevokedCapture, ['员工甲一', 'golden_r1'])
    } finally {
      await wfCtx.close()
      await zlCtx.close()
    }

    // 1D. 陈静跨租户隔离：租户 A 见 R1 -> 切到租户 B 见 R4（手机号隐藏）且 AI 外发零跨租户串味
    const cjCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await cjCtx.newPage()
      await loginWithPassword(page, 'chen_jing', PASSWORDS.chenJing)
      await enterTenantByCode(page, TENANT_ALPHA_CODE)
      await page.goto('/system/users')
      await expect(page.getByText('员工甲一')).toBeVisible()
      await sendAiChatMessage(page, '【模拟:查员工】陈静在租户 A 查询')
      await expect(page.getByTestId('ai-assistant-message').last()).toContainText('员工甲一')
      await expect(page.getByTestId('ai-assistant-message').last()).not.toContainText('员工乙四')

      // 切换至租户 B
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.betaName) }).click()
      await expect(page.getByTestId('tenant-header-name')).toContainText(seed.betaName)
      await page.goto('/system/users')
      await expect(page.getByText('员工乙四')).toBeVisible()
      await expect(page.getByText('13900139004')).toHaveCount(0)

      const beforeBetaCapture = readCaptureLines(capturePath).length
      await sendAiChatMessage(page, '【模拟:查员工】陈静在租户 B 查询')
      await expect(page.getByTestId('ai-assistant-message').last()).toContainText('员工乙四')
      await expect(page.getByTestId('ai-assistant-message').last()).not.toContainText('员工甲一')

      const betaCapture = readCaptureLines(capturePath).slice(beforeBetaCapture)
      assertCaptureSliceScrubbed(betaCapture, ['员工甲一', 'golden_r1', '13900139004'])
    } finally {
      await cjCtx.close()
    }

    // 全量扫描场景 1 产生的所有 JSONL 记录
    const allScenario1Lines = readCaptureLines(capturePath).slice(captureStartCount)
    expect(allScenario1Lines.length).toBeGreaterThanOrEqual(6)
    assertCaptureSliceScrubbed(allScenario1Lines)
  })

  test('02. ADR 0008 双写入确认卡片状态机（一确认一取消 + 人为延迟保存单次续跑 + via_ai 审计 + 重放 409 + 并发版本冲突）', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      const tokenTracker = trackLatestAccessToken(page)
      await loginWithPassword(page, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(page, TENANT_ALPHA_CODE)
      adminAlphaToken = tokenTracker.getToken() || adminAlphaToken

      // 准备 3 份草稿公告（draft1 / draft2 用于双卡验收，draft3 用于并发版本冲突验收）
      const draft1 = await createTenantDraftAnnouncement(page.request, fullstack.backendURL, adminAlphaToken, {
        title: '双卡测试草稿一（原版）',
      })
      const draft2 = await createTenantDraftAnnouncement(page.request, fullstack.backendURL, adminAlphaToken, {
        title: '双卡测试草稿二（原版）',
      })
      const draft3 = await createTenantDraftAnnouncement(page.request, fullstack.backendURL, adminAlphaToken, {
        title: '并发冲突测试草稿三（原版）',
      })

      let resumeRequestCount = 0
      let capturedConversationId = ''
      let holdSecondDecision = false
      let releaseSecondDecision!: () => void
      const secondDecisionGate = new Promise<void>((resolveFn) => {
        releaseSecondDecision = resolveFn
      })

      page.on('request', (req) => {
        const match = req.url().match(/\/api\/v1\/tenant\/ai\/conversations\/([^/]+)\/chat$/)
        if (match && match[1] && req.method() === 'POST') {
          capturedConversationId = match[1]
          try {
            const body = req.postDataJSON() as { trigger?: string }
            if (body.trigger === 'resume-approval') {
              resumeRequestCount += 1
            }
          } catch {
            // ignore
          }
        }
      })

      await page.goto('/system/announcements')
      await sendAiChatMessage(page, `【模拟:双草稿】请更新草稿 ${draft1.id} 和 ${draft2.id}`)

      // 等待两张确认卡片渲染且 Sender 禁用提示「请先处理待确认操作」
      const cards = page.getByTestId('ai-confirmation-card')
      await expect(cards).toHaveCount(2, { timeout: 20_000 })
      await expect(page.getByTestId('ai-sender-disabled-hint')).toContainText('请先处理待确认操作')
      await expect(page.getByTestId('ai-sender-input')).toBeDisabled()

      const card1Id = requireValue(await cards.nth(0).getAttribute('data-confirmation-id'), 'card1Id')
      const card2Id = requireValue(await cards.nth(1).getAttribute('data-confirmation-id'), 'card2Id')
      scenario2ConversationId = capturedConversationId

      // 拦截第 2 张卡片的 decision 保存请求并人为挂起
      await page.route(`**/api/v1/tenant/ai/confirmations/${card2Id}/decision`, async (route) => {
        holdSecondDecision = true
        await secondDecisionGate
        await route.continue()
      })

      // 1) 点击卡片 1「确认执行」-> 此时卡片 2 尚未回答，绝不能触发 resume
      await cards.nth(0).getByTestId('ai-confirmation-approve-btn').click()
      await expect(cards.nth(0)).toContainText('已确认，等待执行')
      expect(resumeRequestCount).toBe(0)

      // 2) 点击卡片 2「取消」-> 进入「提交中」，在 save 落库返回前绝不提前触发 resume
      await cards.nth(1).getByTestId('ai-confirmation-reject-btn').click()
      await expect.poll(() => holdSecondDecision).toBe(true)
      await expect(cards.nth(1)).toContainText('提交中')
      await page.waitForTimeout(400)
      expect(resumeRequestCount).toBe(0)

      // 3) 放行卡片 2 save -> 仅发起恰好 1 次 resume-approval，两张卡更新为「已执行」与「已取消」
      releaseSecondDecision()
      await expect(cards.nth(0)).toContainText('已执行', { timeout: 20_000 })
      await expect(cards.nth(1)).toContainText('已取消', { timeout: 20_000 })
      expect(resumeRequestCount).toBe(1)

      // 4) 核验业务数据：draft1 版本升至 v2 且标题已更新，draft2 保持 v1 原状
      const d1Resp = await page.request.get(`${fullstack.backendURL}/api/v1/tenant/announcements/${draft1.id}`, {
        headers: { Authorization: `Bearer ${adminAlphaToken}` },
      })
      const d1Detail = (await d1Resp.json()) as { version: number; title: string }
      expect(d1Detail.version).toBe(2)
      expect(d1Detail.title).toBe('模拟更新草稿一')

      const d2Resp = await page.request.get(`${fullstack.backendURL}/api/v1/tenant/announcements/${draft2.id}`, {
        headers: { Authorization: `Bearer ${adminAlphaToken}` },
      })
      const d2Detail = (await d2Resp.json()) as { version: number; title: string }
      expect(d2Detail.version).toBe(1)
      expect(d2Detail.title).toBe('双卡测试草稿二（原版）')

      // 5) 核验租户审计包含 via_ai=true 与 confirmation_id
      const auditInfo = await fullstack.inspectAiAuditEvent({
        tenantCode: TENANT_ALPHA_CODE,
        targetId: draft1.id,
      })
      expect(auditInfo.found).toBe(true)
      expect(auditInfo.viaAi).toBe(true)
      expect(auditInfo.confirmationId).toBe(card1Id)

      // 6) 重放已消费确认凭证必须返回 409 AI_CONFIRMATION_INVALID
      const replayResp = await page.request.post(
        `${fullstack.backendURL}/api/v1/tenant/ai/confirmations/${card1Id}/decision`,
        {
          headers: { Authorization: `Bearer ${adminAlphaToken}`, 'Content-Type': 'application/json' },
          data: { decision: 'approve' },
        },
      )
      expect(replayResp.status()).toBe(409)
      const replayBody = (await replayResp.json()) as { code: string }
      expect(replayBody.code).toBe('AI_CONFIRMATION_INVALID')

      // 7) 并发版本冲突验收：生成 draft3(v1) 确认卡 -> 先用普通编辑升至 v2 -> 点击确认执行不覆盖 v2 且卡片显示已失效
      await page.unroute(`**/api/v1/tenant/ai/confirmations/${card2Id}/decision`)
      await page.getByTestId('ai-new-conversation-btn').click()
      await expect(page.getByTestId('ai-confirmation-card')).toHaveCount(0, { timeout: 10_000 })
      await sendAiChatMessage(page, `【模拟:单草稿】请修改草稿 ${draft3.id}`)
      const conflictCard = page.getByTestId('ai-confirmation-card').first()
      await expect(conflictCard).toBeVisible({ timeout: 20_000 })

      const concurrentPatch = await page.request.patch(
        `${fullstack.backendURL}/api/v1/tenant/announcements/${draft3.id}/draft`,
        {
          headers: { Authorization: `Bearer ${adminAlphaToken}`, 'Content-Type': 'application/json' },
          data: {
            expected_version: 1,
            title: '人工并发抢先更新的标题',
          },
        },
      )
      expect(concurrentPatch.status()).toBe(200)

      await conflictCard.getByTestId('ai-confirmation-approve-btn').click()
      await expect(conflictCard).toContainText('已失效', { timeout: 20_000 })

      const d3Resp = await page.request.get(`${fullstack.backendURL}/api/v1/tenant/announcements/${draft3.id}`, {
        headers: { Authorization: `Bearer ${adminAlphaToken}` },
      })
      const d3Detail = (await d3Resp.json()) as { version: number; title: string }
      expect(d3Detail.version).toBe(2)
      expect(d3Detail.title).toBe('人工并发抢先更新的标题')
    } finally {
      await ctx.close()
    }
  })

  test('03. 切换租户立即中止并失效旧租户待确认凭证（切回重放返回 409 session_changed）', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(90_000)
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      const tokenTracker = trackLatestAccessToken(page)
      await loginWithPassword(page, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(page, TENANT_ALPHA_CODE)
      const alphaTokenBefore = tokenTracker.getToken()

      const draft = await createTenantDraftAnnouncement(page.request, fullstack.backendURL, alphaTokenBefore, {
        title: '切租户失效验证草稿',
      })

      await page.goto('/system/announcements')
      await sendAiChatMessage(page, `【模拟:单草稿】切租户验证 ${draft.id}`)
      const pendingCard = page.getByTestId('ai-confirmation-card').first()
      await expect(pendingCard).toBeVisible({ timeout: 20_000 })
      const staleConfId = requireValue(await pendingCard.getAttribute('data-confirmation-id'), 'staleConfId')

      // 通过顶栏切换至租户 Beta -> 立即清理旧租户待确认卡片与语境
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.betaName) }).click()
      await expect(page.getByTestId('tenant-header-name')).toContainText(seed.betaName)
      await expect(page.getByTestId('ai-confirmation-card')).toHaveCount(0)

      // 切回租户 Alpha（session_version 已递增）后重放旧确认凭证 -> 必须返回 409 AI_CONFIRMATION_INVALID (session_changed)
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.alphaName) }).click()
      await expect(page.getByTestId('tenant-header-name')).toContainText(seed.alphaName)
      const alphaTokenAfter = tokenTracker.getToken()
      expect(alphaTokenAfter).not.toBe(alphaTokenBefore)

      const replayResp = await page.request.post(
        `${fullstack.backendURL}/api/v1/tenant/ai/confirmations/${staleConfId}/decision`,
        {
          headers: { Authorization: `Bearer ${alphaTokenAfter}`, 'Content-Type': 'application/json' },
          data: { decision: 'approve' },
        },
      )
      expect(replayResp.status()).toBe(409)
      const replayJson = (await replayResp.json()) as { code: string; detail?: { reason?: string } }
      expect(replayJson.code).toBe('AI_CONFIRMATION_INVALID')
      expect(replayJson.detail?.reason).toBe('session_changed')
    } finally {
      await ctx.close()
    }
  })

  test('04. 强制紧急公告拦截全部 AI 入口（对话、确认卡、四项页面 AI）及运行中第 2 步工具', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(150_000)
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    const zmCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const adminPage = await adminCtx.newPage()
      const adminTokenTracker = trackLatestAccessToken(adminPage)
      await loginWithPassword(adminPage, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(adminPage, TENANT_ALPHA_CODE)
      const freshAdminToken = adminTokenTracker.getToken()

      const zmPage = await zmCtx.newPage()
      const zmTokenTracker = trackLatestAccessToken(zmPage)
      await loginSingleTenantUser(zmPage, 'zhang_ming', PASSWORDS.zhangMing)
      await zmPage.goto('/system/users')
      await expect(zmPage.getByText('员工甲一')).toBeVisible()
      const zmToken = zmTokenTracker.getToken()

      // 先为张明建好一条会话用于验证 /chat 拦截
      const convResp = await zmPage.request.post(`${fullstack.backendURL}/api/v1/tenant/ai/conversations`, {
        headers: { Authorization: `Bearer ${zmToken}` },
      })
      expect(convResp.status()).toBe(201)
      const convId = ((await convResp.json()) as { conversation_id: string }).conversation_id

      // 4A. 发布 5 秒强制紧急公告仅指向张明 -> 验证全部 AI 接口均返回 403 ANNOUNCEMENT_ACK_REQUIRED 且前端弹出 UrgentOverlay
      await publishEnforcedUrgentAnnouncement(adminPage.request, fullstack.backendURL, freshAdminToken, {
        title: 'AI 强制公告门禁拦截测试一',
        minReadSeconds: 5,
        employeeIds: [seed.zmEmployeeId],
      })

      const blockedChecks: Array<{ label: string; url: string; body: Record<string, unknown> }> = [
        {
          label: 'AI 对话',
          url: `${fullstack.backendURL}/api/v1/tenant/ai/conversations/${convId}/chat`,
          body: {
            id: convId,
            messages: [{ id: 'u1', role: 'user', parts: [{ type: 'text', text: '测试门禁' }] }],
            trigger: 'submit-message',
            context: { route_name: 'tenant.users', selected: null, filter: {} },
          },
        },
        {
          label: '确认凭证保存',
          url: `${fullstack.backendURL}/api/v1/tenant/ai/confirmations/00000000-0000-4000-8000-00000000c999/decision`,
          body: { decision: 'approve' },
        },
        {
          label: 'list-filter',
          url: `${fullstack.backendURL}/api/v1/tenant/ai/list-filter`,
          body: { page_key: 'users.employees', query: '在职员工', current_filter: {} },
        },
        {
          label: 'record-summary',
          url: `${fullstack.backendURL}/api/v1/tenant/ai/record-summary`,
          body: { page_key: 'users.employees', target: { list_query: { page: 1, page_size: 20 } } },
        },
        {
          label: 'form-fill',
          url: `${fullstack.backendURL}/api/v1/tenant/ai/form-fill`,
          body: { form_key: 'announcements.edit', input: '维护通知', current_values: {} },
        },
        {
          label: 'writing-assist',
          url: `${fullstack.backendURL}/api/v1/tenant/ai/writing-assist`,
          body: { form_key: 'announcements.edit', mode: 'draft', instruction: '起草', current: {} },
        },
      ]

      for (const check of blockedChecks) {
        const resp = await zmPage.request.post(check.url, {
          headers: { Authorization: `Bearer ${zmToken}`, 'Content-Type': 'application/json' },
          data: check.body,
        })
        expect(resp.status(), `${check.label} 必须返回 403`).toBe(403)
        const json = (await resp.json()) as { code: string }
        expect(json.code, `${check.label} 必须返回 ANNOUNCEMENT_ACK_REQUIRED`).toBe('ANNOUNCEMENT_ACK_REQUIRED')
      }

      // 张明界面收到强制公告全屏遮罩，完成倒计时并点击「我已阅读」解除门禁
      await completeUrgentOverlayAck(zmPage)

      // 4B. 零竞态中途拦截：第 1 步工具完成后在 mock 供应商挂起 -> 发布第 2 条强制公告 -> 放行后第 2 步工具执行前被拦截并弹 UrgentOverlay
      const mockUrl = requireValue(fullstack.mockAiProviderURL, 'mockAiProviderURL')
      const holdArmResp = await adminPage.request.post(`${mockUrl}/__mock/hold-next`, {
        data: { after_tool_results: 1 },
      })
      expect(holdArmResp.status()).toBe(200)

      await sendAiChatMessage(zmPage, '【模拟:两步查员工】测试中途强制公告拦截')

      // 等待第 1 步 employee_search 完成并停在模拟供应商挂起点
      await expect
        .poll(
          async () => {
            const stResp = await adminPage.request.get(`${mockUrl}/__mock/status`)
            const stJson = (await stResp.json()) as { is_holding?: boolean }
            return Boolean(stJson.is_holding)
          },
          { timeout: 20_000 },
        )
        .toBe(true)

      // 挂起期间发布第 2 条强制紧急公告指向张明并等待 active
      await publishEnforcedUrgentAnnouncement(adminPage.request, fullstack.backendURL, freshAdminToken, {
        title: 'AI 运行中途强制公告拦截测试二',
        minReadSeconds: 3,
        employeeIds: [seed.zmEmployeeId],
      })

      // 放行模拟供应商 -> 第 2 步工具被门禁拦截，触发 UrgentOverlay
      await adminPage.request.post(`${mockUrl}/__mock/release-hold`)
      await completeUrgentOverlayAck(zmPage)
    } finally {
      await adminCtx.close()
      await zmCtx.close()
    }
  })

  test('05. AI 管理页（租户设置/只读提示词）、429 主备切换、会话删除正文清零保留计量、月度额度耗尽拦截', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      const tokenTracker = trackLatestAccessToken(page)
      await loginWithPassword(page, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(page, TENANT_ALPHA_CODE)
      const tenantToken = tokenTracker.getToken()

      // 5A. 429 主备切换：触发【模拟:主用429】-> 自动切备用模型成功完成回答
      await page.goto('/system/ai-settings')
      await expect(page.getByTestId('tenant-ai-settings-page')).toBeVisible()
      await sendAiChatMessage(page, '【模拟:主用429】验证限流自动切换备用模型')
      await expect(page.getByTestId('ai-assistant-message').last()).toContainText('已通过备用模型完成回答', {
        timeout: 20_000,
      })

      // 5B. 租户 AI 管理页：自有密钥不含 dev_local、提示词只读、用量与额度展示备切次数 >= 1
      await expect(page.getByTestId('tenant-ai-key-card-deepseek')).toBeVisible()
      await expect(page.getByTestId('tenant-ai-key-card-dev_local')).toHaveCount(0)
      await page.getByRole('tab', { name: '场景模型路由' }).click()
      await page.getByRole('button', { name: '切换至暗色模式' }).click()
      await checkAnalysisPromptOptions(page, 'tenant')
      await page.getByRole('button', { name: '切换至亮色模式' }).click()

      await page.getByRole('tab', { name: '提示词版本' }).click()
      await expect(page.getByTestId('tenant-prompt-card-assistant_chat')).toBeVisible()
      await expect(page.getByRole('button', { name: /编辑提示词|发布提示词/ })).toHaveCount(0)

      await page.getByRole('tab', { name: '用量与额度' }).click()
      await expect(page.getByTestId('tenant-ai-quota-card')).toBeVisible()
      const usageResp = await page.request.get(`${fullstack.backendURL}/api/v1/tenant/ai/usage`, {
        headers: { Authorization: `Bearer ${tenantToken}` },
      })
      expect(usageResp.status()).toBe(200)
      const usageJson = (await usageResp.json()) as {
        used_tokens: number
        platform_key: { fallback_count: number; call_count: number }
      }
      expect(usageJson.used_tokens).toBeGreaterThan(0)
      expect(usageJson.platform_key.fallback_count).toBeGreaterThanOrEqual(1)

      // 5C. 会话删除：确认文案提示「正文立即清除、保留计量与工具审计」，删除后核验 DB ai_messages=0 且 ai_model_calls/confirmations 保留
      expect(scenario2ConversationId).toBeTruthy()
      await openAiSidebarIfClosed(page)
      await page.getByTestId('ai-history-toggle-btn').click()
      await page.getByRole('button', { name: '管理我的分析会话' }).click()
      const cleanup = page.getByRole('region', { name: '分析会话清理' })
      await expect(cleanup.getByRole('button', { name: /删除分析会话/ })).toHaveCount(4)
      await expect(cleanup).not.toContainText('支持哪些节点类型')
      await expect(cleanup).not.toContainText(/按维度统计数量|将空值填零|将度量乘以二/)
      for (const id of analysisConversationIds) {
        const remove = cleanup.getByRole('button', { name: new RegExp(`删除分析会话 .*${id.slice(-8)}$`) })
        await remove.click()
        const confirm = page.getByRole('alertdialog')
        await confirm.getByRole('button', { name: '确认删除' }).click()
        await expect(confirm).toBeHidden()
        await expect(remove).toHaveCount(0)
      }
      await expect(cleanup).toContainText('暂无分析会话')
      await page.getByTestId(`ai-delete-conv-${scenario2ConversationId}`).click()
      await expect(page.getByText(/正文立即清除、保留计量与工具审计/)).toBeVisible()
      await page.getByTestId('ai-delete-conv-confirm-btn').click()
      await expect(page.getByTestId('ai-delete-conv-confirm-btn')).toBeHidden()

      const convDbState = await fullstack.inspectAiConversationState({
        tenantCode: TENANT_ALPHA_CODE,
        conversationId: scenario2ConversationId,
      })
      expect(convDbState.conversationExists).toBe(true)
      expect(convDbState.deletedAt).not.toBeNull()
      expect(convDbState.messageCount).toBe(0)
      expect(convDbState.modelCallCount).toBeGreaterThanOrEqual(1)
      expect(convDbState.confirmationCount).toBeGreaterThanOrEqual(2)

      // 5D. 月度额度耗尽拦截：打开独立平台会话获取新鲜平台令牌，将租户所属套餐 ai_monthly_token_quota 调为 1 -> 触发 PLAN_LIMIT_EXCEEDED -> 恢复配额
      const platCtx = await openFreshContext(browser, fullstack.baseURL)
      let freshPlatformToken = ''
      try {
        const platPage = await platCtx.newPage()
        const platTokenTracker = trackLatestAccessToken(platPage)
        await loginWithPassword(platPage, seed.adminUsername, PASSWORDS.admin)
        await enterPlatformFromSelectTenant(platPage)
        freshPlatformToken = platTokenTracker.getToken()
        expect(freshPlatformToken).toBeTruthy()

        const plansResp = await platPage.request.get(`${fullstack.backendURL}/api/v1/platform/plans`, {
          headers: { Authorization: `Bearer ${freshPlatformToken}` },
        })
        expect(plansResp.status()).toBe(200)
        const plansJson = (await plansResp.json()) as { items: Array<{ plan_id: string; code: string }> }
        const basicPlanId = requireValue(plansJson.items[0]?.plan_id, 'basicPlanId')

        const planDetailResp = await platPage.request.get(
          `${fullstack.backendURL}/api/v1/platform/plans/${basicPlanId}`,
          {
            headers: { Authorization: `Bearer ${freshPlatformToken}` },
          },
        )
        expect(planDetailResp.status()).toBe(200)
        const planDetail = (await planDetailResp.json()) as {
          name: string
          version: number
          permission_codes: string[]
          quotas: {
            max_users: number
            storage_quota_gb: number
            max_concurrent_tasks: number
            ai_monthly_token_quota: number
            ai_requests_per_user_per_minute: number
          }
        }

        const lowerQuotaResp = await platPage.request.put(
          `${fullstack.backendURL}/api/v1/platform/plans/${basicPlanId}`,
          {
            headers: { Authorization: `Bearer ${freshPlatformToken}`, 'Content-Type': 'application/json' },
            data: {
              name: planDetail.name,
              permission_codes: planDetail.permission_codes,
              quotas: { ...planDetail.quotas, ai_monthly_token_quota: 1 },
              version: planDetail.version,
            },
          },
        )
        expect(lowerQuotaResp.status()).toBe(200)
        const loweredPlan = (await lowerQuotaResp.json()) as { version: number }

        try {
          await page.getByTestId('ai-new-conversation-btn').click()
          await sendAiChatMessage(page, '测试额度耗尽后的拦截提示')
          await expect(page.getByTestId('ai-chat-error')).toContainText(/本月平台 AI 额度(?:不足|已用尽)/, {
            timeout: 15_000,
          })
        } finally {
          // 无论如何恢复原月度额度，确保场景 6 正常执行
          await platPage.request.put(`${fullstack.backendURL}/api/v1/platform/plans/${basicPlanId}`, {
            headers: { Authorization: `Bearer ${freshPlatformToken}`, 'Content-Type': 'application/json' },
            data: {
              name: planDetail.name,
              permission_codes: planDetail.permission_codes,
              quotas: planDetail.quotas,
              version: loweredPlan.version,
            },
          })
        }
      } finally {
        await platCtx.close()
      }
    } finally {
      await ctx.close()
    }
  })

  test('06. 页面级 AI 实测（AiFilter/AiSummary/AiFill/AiWritingAssist）+ 亮暗双主题无溢出与零控制台错误', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)
    mkdirSync(SCREENSHOTS_DIR, { recursive: true })
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()

      await loginWithPassword(page, seed.adminUsername, PASSWORDS.admin)
      await enterTenantByCode(page, TENANT_ALPHA_CODE)
      const errors = trackConsoleAndPageErrors(page)

      // 6A. 用户管理页：<AiFilter> 回填筛选栏不自动查询 + <AiSummary> 列表与详情受限摘要
      await page.goto('/system/users')
      await expect(page.getByText('员工甲一')).toBeVisible()

      let employeeListFetchCount = 0
      page.on('request', (req) => {
        if (req.url().includes('/api/v1/tenant/users/employees?') && req.method() === 'GET') {
          employeeListFetchCount += 1
        }
      })

      await page.getByTestId('ai-filter-trigger').click()
      await page.getByTestId('ai-filter-input').fill('查找正常在职员工')
      await page.getByTestId('ai-filter-generate-btn').click()
      await expect(page.getByTestId('ai-filter-result')).toContainText('正常在职员工', { timeout: 15_000 })

      const countBeforeApply = employeeListFetchCount
      await page.getByTestId('ai-filter-apply-btn').click()
      await expect(page.getByTestId('ai-filter-dialog')).toBeHidden()
      await expect(page.locator('#filter-user-status')).toHaveAttribute('data-value', 'active')
      await page.waitForTimeout(300)
      // 回填后绝不自动触发查询
      expect(employeeListFetchCount).toBe(countBeforeApply)

      // 手动点击「查询」后才发起列表查询
      await page.getByRole('button', { name: '查询' }).click()
      await expect.poll(() => employeeListFetchCount).toBeGreaterThan(countBeforeApply)

      // 详情抽屉 <AiSummary>
      await page.getByRole('button', { name: '详情' }).first().click()
      await page.getByTestId('ai-summary-trigger-users.employee').click()
      await expect(page.getByTestId('ai-summary-dialog-users.employee')).toContainText('已按字段策略与外发清单处理')
      await expect(page.getByTestId('ai-summary-content-users.employee')).toContainText('受限记录摘要')
      await page.getByTestId('ai-summary-dialog-users.employee').getByRole('button', { name: '关闭' }).click()
      await expect(page.getByTestId('ai-summary-dialog-users.employee')).toBeHidden()
      await page
        .getByRole('dialog', { name: /员工详情/ })
        .getByRole('button', { name: '关闭' })
        .click()
      await expect(page.getByRole('dialog', { name: /员工详情/ })).toBeHidden()

      // 6B. 亮暗双主题 + 全局 AI 侧栏展开态无横向溢出截图留档
      await openAiSidebarIfClosed(page)
      const lightOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)
      expect(lightOverflow).toBe(false)
      await page.screenshot({ path: resolve(SCREENSHOTS_DIR, 'users-ai-light.png'), fullPage: false })

      await page.getByRole('button', { name: '切换至暗色模式' }).click()
      await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
      const darkOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)
      expect(darkOverflow).toBe(false)
      await page.screenshot({ path: resolve(SCREENSHOTS_DIR, 'users-ai-dark.png'), fullPage: false })
      await page.getByRole('button', { name: '切换至亮色模式' }).click()

      // 6C. 租户公告新建草稿页：<AiFill> 与 <AiWritingAssist> 均不自动保存且不触碰强制模式
      await page.goto('/system/announcements/new')
      await expect(page.getByTestId('ai-fill-trigger')).toBeVisible()
      await expect(page.getByTestId('ai-writing-assist-bar')).toBeVisible()

      let draftSaveCount = 0
      page.on('request', (req) => {
        if (req.url().endsWith('/api/v1/tenant/announcements') && req.method() === 'POST') {
          draftSaveCount += 1
        }
      })

      await page.getByTestId('ai-fill-trigger').click()
      await page.getByTestId('ai-fill-input').fill('发一条系统维护通知给全员，开启强制模式')
      await page.getByTestId('ai-fill-generate-btn').click()
      await expect(page.getByTestId('ai-fill-preview')).toContainText('关于周五晚间系统例行维护的通知', {
        timeout: 15_000,
      })
      await expect(page.getByTestId('ai-fill-unresolved')).toContainText('强制模式')
      await page.getByTestId('ai-fill-apply-btn').click()
      await expect(page.getByLabel('公告标题')).toHaveValue('关于周五晚间系统例行维护的通知')
      expect(draftSaveCount).toBe(0)

      await page.getByTestId('ai-writing-mode-draft').click()
      await page.getByTestId('ai-writing-instruction').fill('起草系统维护公告正文')
      await page.getByTestId('ai-writing-generate-btn').click()
      await expect(page.getByTestId('ai-writing-preview')).toContainText('系统维护通知', { timeout: 15_000 })
      await page.getByTestId('ai-writing-replace-btn').click()
      await expect(page.getByTestId('ai-writing-dialog')).toBeHidden()
      expect(draftSaveCount).toBe(0)

      // 全流程零控制台错误、零未捕获异常
      expect(errors.pageErrors).toEqual([])
      expect(errors.consoleErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })
})
