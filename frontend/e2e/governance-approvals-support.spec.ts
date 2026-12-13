import { randomBytes } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { inflateRawSync } from 'node:zlib'

import { expect, test as base, type Browser, type BrowserContext, type Download, type Page } from '@playwright/test'

import {
  isProcessGroupAlive,
  startFullstackEnv,
  type FullstackEnv,
  type OrgAuthGoldenSeedResult,
} from './support/fullstack-harness'
import {
  ensureSidebarGroupExpanded,
  fillProDateTimePicker,
  selectProOptionByText,
  selectProOptionByValue,
} from './support/ui-helpers'

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_governance',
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
const TENANT_ALPHA_CODE = `e2e_s3ba_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_s3bb_${RUN_TAG}`
const TENANT_DELETE_CODE = `e2e_s3bd_${RUN_TAG}`

const PASSWORDS = {
  adminA: `AdminA!S3B2026#${RUN_TAG}`,
  adminB: `AdminB!S3B2026#${RUN_TAG}`,
  adminBReset: `AdminB2!S3B2026#${RUN_TAG}`,
  adminC: `AdminC!S3B2026#${RUN_TAG}`,
  liHua: `LiHua!S3B2026#${RUN_TAG}`,
  wangFang: `WangFang!S3B2026#${RUN_TAG}`,
  zhaoLei: `ZhaoLei!S3B2026#${RUN_TAG}`,
  chenJing: `ChenJing!S3B2026#${RUN_TAG}`,
  orgOnlyViewer: `OrgViewer!S3B2026#${RUN_TAG}`,
} as const

function readZipEntries(zipBuffer: Buffer): Map<string, Buffer> {
  const entries = new Map<string, Buffer>()
  let eocdOffset = -1
  for (let i = zipBuffer.length - 22; i >= Math.max(0, zipBuffer.length - 65_557); i -= 1) {
    if (zipBuffer.readUInt32LE(i) === 0x06054b50) {
      eocdOffset = i
      break
    }
  }
  if (eocdOffset < 0) {
    throw new Error('无效的 .xlsx ZIP 结构：未找到 EOCD')
  }
  const totalEntries = zipBuffer.readUInt16LE(eocdOffset + 10)
  const cdOffset = zipBuffer.readUInt32LE(eocdOffset + 16)
  let ptr = cdOffset
  for (let idx = 0; idx < totalEntries; idx += 1) {
    if (zipBuffer.readUInt32LE(ptr) !== 0x02014b50) {
      throw new Error('无效的 .xlsx 中央目录条目签名')
    }
    const compressionMethod = zipBuffer.readUInt16LE(ptr + 10)
    const compressedSize = zipBuffer.readUInt32LE(ptr + 20)
    const nameLen = zipBuffer.readUInt16LE(ptr + 28)
    const extraLen = zipBuffer.readUInt16LE(ptr + 30)
    const commentLen = zipBuffer.readUInt16LE(ptr + 32)
    const localHeaderOffset = zipBuffer.readUInt32LE(ptr + 42)
    const name = zipBuffer.subarray(ptr + 46, ptr + 46 + nameLen).toString('utf8')

    const localNameLen = zipBuffer.readUInt16LE(localHeaderOffset + 26)
    const localExtraLen = zipBuffer.readUInt16LE(localHeaderOffset + 28)
    const dataStart = localHeaderOffset + 30 + localNameLen + localExtraLen
    const rawSlice = zipBuffer.subarray(dataStart, dataStart + compressedSize)
    entries.set(name, compressionMethod === 8 ? inflateRawSync(rawSlice) : Buffer.from(rawSlice))
    ptr += 46 + nameLen + extraLen + commentLen
  }
  return entries
}

function decodeXmlEntities(raw: string): string {
  return raw
    .replaceAll('&lt;', '<')
    .replaceAll('&gt;', '>')
    .replaceAll('&quot;', '"')
    .replaceAll('&apos;', "'")
    .replaceAll('&amp;', '&')
}

function colLettersToIndex(letters: string): number {
  let col = 0
  for (let i = 0; i < letters.length; i += 1) {
    col = col * 26 + (letters.charCodeAt(i) - 64)
  }
  return col - 1
}

function parseXlsxWorksheetRows(filePath: string): string[][] {
  const entries = readZipEntries(readFileSync(filePath))
  const sharedStringsXml = entries.get('xl/sharedStrings.xml')?.toString('utf8') ?? ''
  const sharedStrings: string[] = []
  for (const siMatch of sharedStringsXml.matchAll(/<si\b[^>]*>([\s\S]*?)<\/si>/g)) {
    const texts: string[] = []
    for (const tMatch of siMatch[1].matchAll(/<t\b[^>]*>([\s\S]*?)<\/t>/g)) {
      texts.push(decodeXmlEntities(tMatch[1]))
    }
    sharedStrings.push(texts.join(''))
  }

  const sheetXml = entries.get('xl/worksheets/sheet1.xml')?.toString('utf8')
  if (!sheetXml) {
    throw new Error('导出的 .xlsx 缺少 xl/worksheets/sheet1.xml')
  }

  const rows: string[][] = []
  for (const rowMatch of sheetXml.matchAll(/<row\b[^>]*>([\s\S]*?)<\/row>/g)) {
    const rowCells: string[] = []
    for (const cellMatch of rowMatch[1].matchAll(/<c\b([^>]*)>([\s\S]*?)<\/c>/g)) {
      const attrs = cellMatch[1]
      const body = cellMatch[2]
      const refMatch = /\br="([A-Z]+)\d+"/.exec(attrs)
      const colIdx = refMatch ? colLettersToIndex(refMatch[1]) : rowCells.length
      const typeMatch = /\bt="([^"]+)"/.exec(attrs)
      const cellType = typeMatch ? typeMatch[1] : ''

      let value: string
      if (cellType === 'inlineStr') {
        const texts: string[] = []
        for (const tMatch of body.matchAll(/<t\b[^>]*>([\s\S]*?)<\/t>/g)) {
          texts.push(decodeXmlEntities(tMatch[1]))
        }
        value = texts.join('')
      } else {
        const vMatch = /<v>([\s\S]*?)<\/v>/.exec(body)
        const rawValue = vMatch ? decodeXmlEntities(vMatch[1]) : ''
        if (cellType === 's') {
          const idx = Number.parseInt(rawValue, 10)
          value = Number.isInteger(idx) ? (sharedStrings[idx] ?? '') : ''
        } else {
          value = rawValue
        }
      }
      while (rowCells.length <= colIdx) {
        rowCells.push('')
      }
      rowCells[colIdx] = value
    }
    if (rowCells.length > 0) {
      rows.push(rowCells)
    }
  }
  return rows
}

async function readDownloadRows(download: Download): Promise<string[][]> {
  const path = await download.path()
  if (!path) {
    throw new Error('下载文件未落盘，无法读取路径')
  }
  return parseXlsxWorksheetRows(path)
}

function formatShanghaiDateTimeLocalAfterSeconds(secondsFromNow: number): string {
  const target = new Date(Date.now() + secondsFromNow * 1000)
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(target)
  const pick = (type: Intl.DateTimeFormatPartTypes) => parts.find((p) => p.type === type)?.value ?? '00'
  return `${pick('year')}-${pick('month')}-${pick('day')}T${pick('hour')}:${pick('minute')}:${pick('second')}`
}

async function selectOptionByPartialText(selectLocator: ReturnType<Page['locator']>, needle: string): Promise<void> {
  await selectProOptionByText(selectLocator.page(), selectLocator, needle)
}

async function openFreshContext(browser: Browser, baseURL: string): Promise<BrowserContext> {
  return browser.newContext({
    baseURL,
    acceptDownloads: true,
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

  await expect(page).toHaveURL(/\/change-password$/)
  await page.getByPlaceholder('请输入当前密码').fill(input.initialPassword)
  await page.getByPlaceholder('请输入新密码').fill(input.newPassword)
  await page.getByPlaceholder('请再次输入新密码').fill(input.newPassword)
  await page.getByRole('button', { name: '确认修改密码' }).click()
  await expect(page).not.toHaveURL(/\/change-password$/)
}

async function loginWithPassword(page: Page, username: string, password: string): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
  await page.getByPlaceholder('请输入用户名或邮箱').fill(username)
  await page.getByPlaceholder('请输入密码').fill(password)
  await page.getByRole('button', { name: '登录' }).click()
}

async function enterPlatformWorkspace(page: Page): Promise<void> {
  await expect(page).toHaveURL(/\/(select-tenant|platform\/)/)
  if (page.url().includes('/select-tenant')) {
    await page.getByRole('button', { name: /进入平台管理/ }).click()
  }
  await expect(page).toHaveURL(/\/platform\//)
}

async function enterTenantFromSelectPage(page: Page, tenantCode: string): Promise<void> {
  await expect(page).toHaveURL(/\/select-tenant/)
  const tenantBtn = page.getByRole('button', { name: new RegExp(tenantCode) })
  await expect(tenantBtn).toBeVisible()
  await tenantBtn.click()
  await expect(page).toHaveURL(/\/system\//)
}

/** 审批重要通知弹窗接入后，审批人进入审批中心时需先确认弹窗再操作表格。 */
async function dismissImportantReminder(page: Page): Promise<void> {
  const dialog = page.getByTestId('important-reminder-dialog')
  await expect(dialog).toBeVisible({ timeout: 10_000 })
  for (let i = 0; i < 5; i += 1) {
    if (!(await dialog.isVisible())) {
      break
    }
    await dialog.getByRole('button', { name: '我知道了' }).click()
    await expect(dialog).toBeHidden({ timeout: 10_000 })
  }
}

interface DirectApiSession {
  accessToken: string
  cookies: string
}

async function apiLogin(
  backendURL: string,
  username: string,
  password: string,
  target: { mode: 'platform' } | { mode: 'tenant'; tenantId: string },
): Promise<DirectApiSession> {
  const loginRes = await fetch(`${backendURL}/api/v1/session/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ login: username, password }),
  })
  if (loginRes.status !== 200) {
    throw new Error(`API 登录 ${username} 失败（${String(loginRes.status)}）：${await loginRes.text()}`)
  }
  const setCookies = loginRes.headers.getSetCookie().map((c) => c.split(';')[0] ?? '')
  const cookies = setCookies.join('; ')
  const body = (await loginRes.json()) as { access_token: string; next_step: string }
  let accessToken = body.access_token

  if (target.mode === 'platform' && body.next_step === 'tenant_selection') {
    const enterRes = await fetch(`${backendURL}/api/v1/session/platform`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${accessToken}`,
        Cookie: cookies,
      },
    })
    if (enterRes.status !== 200) {
      throw new Error(`API 进入平台管理失败（${String(enterRes.status)}）：${await enterRes.text()}`)
    }
    const enterBody = (await enterRes.json()) as { access_token: string }
    accessToken = enterBody.access_token
  } else if (target.mode === 'tenant' && body.next_step === 'tenant_selection') {
    const switchRes = await fetch(`${backendURL}/api/v1/session/tenant`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${accessToken}`,
        Cookie: cookies,
      },
      body: JSON.stringify({ tenant_id: target.tenantId }),
    })
    if (switchRes.status !== 200) {
      throw new Error(`API 切换租户失败（${String(switchRes.status)}）：${await switchRes.text()}`)
    }
    const switchBody = (await switchRes.json()) as { access_token: string }
    accessToken = switchBody.access_token
  }
  return { accessToken, cookies }
}

test.describe.serial('权限治理、高危审批与平台排障全栈端到端验收（双实例 uvicorn + worker + PostgreSQL 18）', () => {
  let seed!: OrgAuthGoldenSeedResult
  let adminBUsername = ''
  let adminCUsername = ''

  test.beforeAll(async ({ browser, fullstack }) => {
    // Playwright 默认 beforeAll 仅 30s，黄金样表灌数 + 首次 Vite 冷编译登录需放宽至 150s（与通知与公告 E2E 一致）
    test.setTimeout(150_000)
    expect(fullstack.workerPid).not.toBeNull()
    expect(isProcessGroupAlive(fullstack.workerPid)).toBe(true)
    expect(fullstack.secondaryBaseURL).not.toBeNull()
    expect(fullstack.secondaryBackendURL).not.toBeNull()

    seed = await fullstack.seedOrgAuthGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })

    // 首次登录完成默认平台管理员（也是 alpha/beta 初始租户管理员）改密
    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      await loginAndCompleteFirstPasswordChange(page, {
        username: seed.adminUsername,
        initialPassword: seed.initialPasswords[seed.adminUsername],
        newPassword: PASSWORDS.adminA,
      })
      await expect(page).toHaveURL(/\/select-tenant/)
    } finally {
      await ctx.close()
    }
  })

  test('场景 1（单首管 CLI 第二审批）：单平台管理员发起删除停用租户，网页端不可审批，CLI 复核执行并写入操作系统用户与署名审计', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(90_000)

    const ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      const { pageErrors } = trackBrowserErrors(page)

      await loginWithPassword(page, seed.adminUsername, PASSWORDS.adminA)
      await enterPlatformWorkspace(page)

      // 1. 开通一个临时租户供停用与删除验收
      await page.goto('/platform/tenants')
      await expect(page.getByRole('heading', { name: '租户管理' })).toBeVisible()
      await page.getByRole('button', { name: '开通租户' }).click()
      const createDialog = page.getByRole('dialog')
      await expect(createDialog).toBeVisible()
      await createDialog.getByPlaceholder('如 alpha、sales_team').fill(TENANT_DELETE_CODE)
      await createDialog.getByPlaceholder('如 阿尔法事业部').fill('待删测试租户')
      await createDialog.getByRole('button', { name: /绑定套餐|请选择启用中的功能套餐/ }).click()
      await page.getByRole('option', { name: /s3a_e2e_plan/ }).click()
      await createDialog.getByText('新建账号', { exact: true }).click()
      await createDialog.getByPlaceholder('如 alpha_admin', { exact: true }).fill(`del_adm_${RUN_TAG}`)
      await createDialog.getByPlaceholder('如 张明', { exact: true }).fill('待删租户管理员')
      await createDialog
        .getByPlaceholder('如 alpha_admin@example.com', { exact: true })
        .fill(`del_adm_${RUN_TAG}@example.com`)
      await createDialog.getByRole('button', { name: '提交开通' }).click()
      const pwdModal = page.getByRole('dialog')
      await expect(pwdModal.getByRole('heading', { name: '初始管理员密码已生成' })).toBeVisible()
      await pwdModal
        .getByRole('button', { name: /我已妥善保存|关闭/ })
        .first()
        .click()

      // 等待开通完成进入已就绪状态
      await expect(async () => {
        await page.reload()
        const row = page.getByRole('row', { name: new RegExp(TENANT_DELETE_CODE) })
        await expect(row).toContainText('已就绪')
      }).toPass({ timeout: 35_000, intervals: [1_000] })

      // 2. 停用该租户
      const targetRow = page.getByRole('row', { name: new RegExp(TENANT_DELETE_CODE) })
      await targetRow.getByRole('button', { name: '停用' }).click()
      const disableDialog = page.getByRole('alertdialog')
      await disableDialog.getByRole('button', { name: '确认停用' }).click()
      await expect(page.getByRole('row', { name: new RegExp(TENANT_DELETE_CODE) })).toContainText('已停用')

      // 3. 发起删除已停用租户高危审批
      await page
        .getByRole('row', { name: new RegExp(TENANT_DELETE_CODE) })
        .getByRole('button', { name: '申请删除' })
        .click()
      const approvalModal = page.getByRole('dialog')
      await expect(approvalModal).toBeVisible()
      await approvalModal.locator('textarea').fill('E2E 清理已停用测试租户')
      await approvalModal.getByRole('button', { name: '提交删除审批' }).click()
      await expect(approvalModal).toContainText('高危审批单已提交')
      await approvalModal.getByRole('button', { name: '前往高危审批中心' }).click()

      // 4. 在平台审批中心核验单首管 CLI 模式：显示命令模板、无批准按钮
      await page.goto('/platform/approvals?tab=all')
      await expect(page.getByRole('heading', { name: '平台高危审批中心' })).toBeVisible()
      const approvalRow = page.getByRole('row').filter({ hasText: TENANT_DELETE_CODE })
      await expect(approvalRow).toBeVisible()
      await expect(approvalRow).toContainText('单首管命令行复核')
      await approvalRow.getByRole('button', { name: '查看详情' }).click()

      const detailDrawer = page.getByRole('dialog')
      await expect(detailDrawer).toContainText('网页端不可审批（单首管命令行复核模式）')
      await expect(detailDrawer.getByRole('button', { name: '批准并执行' })).toHaveCount(0)
      const cliCommandText = await detailDrawer.getByTestId('cli-approval-command').textContent()
      expect(cliCommandText).not.toBeNull()
      const idMatch = /approve-high-risk\s+([0-9a-f-]{36})/i.exec(cliCommandText ?? '')
      expect(idMatch).not.toBeNull()
      const approvalId = idMatch?.[1] ?? ''

      // 5. 以真实子进程执行 CLI 第二审批命令
      const cliRes = await fullstack.approveHighRiskByCli({
        approvalId,
        operator: 'E2E 复核人',
        reason: '权限治理端到端验收',
      })
      expect(cliRes.exitCode, cliRes.stderr || cliRes.stdout).toBe(0)

      // 6. 刷新审批中心核验已执行，租户列表核验租户已消失
      await page.goto('/platform/approvals?tab=all')
      await expect(page.getByRole('row').filter({ hasText: TENANT_DELETE_CODE })).toContainText('已执行')

      await page.goto('/platform/tenants')
      await expect(page.getByRole('row').filter({ hasText: TENANT_DELETE_CODE })).toHaveCount(0)

      // 7. 核验平台审计记录含 CLI 操作系统用户与署名
      const api = await apiLogin(fullstack.backendURL, seed.adminUsername, PASSWORDS.adminA, { mode: 'platform' })
      const auditFrom = new Date(Date.now() - 3600_000).toISOString()
      const auditTo = new Date(Date.now() + 300_000).toISOString()
      const auditRes = await fetch(
        `${fullstack.backendURL}/api/v1/platform/audit-logs?action=high_risk_approval.approved_cli&occurred_from=${encodeURIComponent(auditFrom)}&occurred_to=${encodeURIComponent(auditTo)}&page_size=20`,
        { headers: { Authorization: `Bearer ${api.accessToken}` } },
      )
      expect(auditRes.status).toBe(200)
      const auditBody = (await auditRes.json()) as {
        items: Array<{ target_id?: string | null; detail?: Record<string, unknown> | null; reason?: string | null }>
      }
      const matchedAudit = auditBody.items.find((item) => item.target_id === approvalId)
      expect(matchedAudit).toBeDefined()
      const serializedAudit = JSON.stringify(matchedAudit)
      expect(serializedAudit).toContain('E2E 复核人')
      expect(serializedAudit).toContain('os_user')

      expect(pageErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })

  test('场景 2（李华拒绝优先）：管理员在员工授权页签配置拒绝规则，李华所见 R1 手机号脱敏、导出被拒，有效权限溯源显示被成员拒绝规则压降', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(60_000)

    // 1. 管理员进入 alpha -> 打开李华详情抽屉 -> 授权页签删除预置拒绝后通过 UI 重新添加两条拒绝规则
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await adminCtx.newPage()
      const { pageErrors } = trackBrowserErrors(page)

      await loginWithPassword(page, seed.adminUsername, PASSWORDS.adminA)
      await enterTenantFromSelectPage(page, TENANT_ALPHA_CODE)
      await page.goto('/system/users')

      const grid = page.getByRole('grid', { name: '员工列表' })
      await expect(grid).toBeVisible()
      await grid.getByRole('row', { name: 'SUBJ_LH' }).getByRole('button', { name: '详情' }).click()

      const drawer = page.getByRole('dialog')
      await expect(drawer).toBeVisible()
      await drawer.getByRole('tab', { name: '授权' }).click()

      const denySection = drawer.locator('section[aria-label="成员拒绝规则"]')
      await expect(denySection).toBeVisible()

      // 删除预置的拒绝规则，完整走 UI 新增拒绝规则路径
      while ((await denySection.getByRole('button', { name: '删除' }).count()) > 0) {
        const beforeCount = await denySection.getByRole('button', { name: '删除' }).count()
        await denySection.getByRole('button', { name: '删除' }).first().click()
        await expect(denySection.getByRole('button', { name: '删除' })).toHaveCount(beforeCount - 1)
      }

      // 新增 1：销售一部拒绝导出员工（user:employee:export）
      await selectOptionByPartialText(denySection.getByRole('button', { name: /拒绝规则部门域/ }), '销售一部')
      await selectProOptionByValue(page, denySection.getByRole('button', { name: /拒绝规则类型/ }), 'permission')
      await selectProOptionByValue(
        page,
        denySection.getByRole('button', { name: /拒绝权限码/ }),
        'user:employee:export',
      )
      await denySection.getByRole('button', { name: '添加拒绝规则' }).click()
      await expect(denySection).toContainText('导出员工')

      // 新增 2：销售一部拒绝手机号明文
      await selectOptionByPartialText(denySection.getByRole('button', { name: /拒绝规则部门域/ }), '销售一部')
      await selectProOptionByValue(page, denySection.getByRole('button', { name: /拒绝规则类型/ }), 'field')
      await selectProOptionByValue(
        page,
        denySection.getByRole('button', { name: /拒绝敏感字段/ }),
        'user.employee.phone',
      )
      await selectProOptionByValue(page, denySection.getByRole('button', { name: /拒绝字段级别/ }), 'plain')
      await denySection.getByRole('button', { name: '添加拒绝规则' }).click()
      await expect(denySection).toContainText('拒绝明文')

      // 打开有效权限溯源抽屉并断言压降原因
      await drawer.getByRole('button', { name: '有效权限' }).click()
      const traceDialog = page.getByRole('dialog').last()
      await expect(traceDialog).toContainText('有效权限溯源')
      await expect(traceDialog).toContainText('部门域：销售一部')
      await expect(traceDialog).toContainText('被成员拒绝规则压降')
      await expect(traceDialog).toContainText('最终：脱敏')

      expect(pageErrors).toEqual([])
    } finally {
      await adminCtx.close()
    }

    // 2. 李华登录核验 R1 脱敏手机号与导出拒绝
    const liHuaCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await liHuaCtx.newPage()
      await loginAndCompleteFirstPasswordChange(page, {
        username: 'li_hua',
        initialPassword: seed.initialPasswords.li_hua,
        newPassword: PASSWORDS.liHua,
      })
      await expect(page).toHaveURL(/\/system\/users/)

      const grid = page.getByRole('grid', { name: '员工列表' })
      await expect(grid).toBeVisible()
      const r1Row = grid.getByRole('row', { name: 'R1' })
      await expect(r1Row).toContainText('138****8001')
      await expect(r1Row).not.toContainText('13800138001')
      await expect(page.getByRole('button', { name: '导出' })).toHaveCount(0)

      const liHuaApi = await apiLogin(fullstack.backendURL, 'li_hua', PASSWORDS.liHua, {
        mode: 'tenant',
        tenantId: seed.alphaTenantId,
      })
      const exportRes = await fetch(`${fullstack.backendURL}/api/v1/tenant/users/exports`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${liHuaApi.accessToken}`,
        },
        body: JSON.stringify({ scope: 'all_filtered' }),
      })
      expect(exportRes.status).toBe(403)
      const errBody = (await exportRes.json()) as { code: string }
      expect(errBody.code).toBe('PERMISSION_DENIED')
    } finally {
      await liHuaCtx.close()
    }
  })

  test('场景 3（赵磊委托封顶、跨实例停用失权即失效、真实短时长到期失效与审计）', async ({ browser, fullstack }) => {
    test.setTimeout(120_000)

    const wangFangCtx = await openFreshContext(browser, fullstack.baseURL)
    const zhaoLeiCtx = await openFreshContext(browser, fullstack.baseURL)
    const secondaryAdminCtx = await openFreshContext(browser, String(fullstack.secondaryBaseURL))

    try {
      const wfPage = await wangFangCtx.newPage()
      const zlPage = await zhaoLeiCtx.newPage()
      const admin2Page = await secondaryAdminCtx.newPage()

      // 1. 王芳完成首登改密，经顶栏“我的委托”向赵磊发起 24h 委托（查看/编辑/导出，销售一部）
      await loginAndCompleteFirstPasswordChange(wfPage, {
        username: 'wang_fang',
        initialPassword: seed.initialPasswords.wang_fang,
        newPassword: PASSWORDS.wangFang,
      })
      await expect(wfPage).toHaveURL(/\/system\/users/)
      await wfPage.goto('/me/delegations')
      await expect(wfPage.getByRole('heading', { name: '我的委托' })).toBeVisible()

      await wfPage.getByRole('button', { name: '发起委托' }).click()
      const delModal = wfPage.getByRole('dialog')
      await expect(delModal).toBeVisible()
      await selectOptionByPartialText(delModal.locator('#delegation-delegatee'), '赵磊')
      await delModal.getByText('查看员工', { exact: false }).first().click()
      await delModal.getByText('编辑与调岗员工', { exact: false }).first().click()
      await delModal.getByText('导出员工', { exact: false }).first().click()
      await fillProDateTimePicker(
        delModal.locator('#delegation-ends-at'),
        formatShanghaiDateTimeLocalAfterSeconds(24 * 3600),
      )
      await delModal.locator('#delegation-reason').fill('王芳出差委托 24 小时')
      await delModal.getByRole('button', { name: '确认发起委托' }).click()
      await expect(wfPage.locator('body')).toContainText('发起权限委托')

      // 2. 赵磊首次登录改密 -> 列表可见 R1 明文、有编辑按钮、导出含 R1 明文
      await loginAndCompleteFirstPasswordChange(zlPage, {
        username: 'zhao_lei',
        initialPassword: seed.initialPasswords.zhao_lei,
        newPassword: PASSWORDS.zhaoLei,
      })
      await expect(zlPage).toHaveURL(/\/system\/users/)

      const zlGrid = zlPage.getByRole('grid', { name: '员工列表' })
      await expect(zlGrid).toBeVisible()
      const zlR1Row = zlGrid.getByRole('row', { name: 'R1' })
      await expect(zlR1Row).toContainText('13800138001')
      await expect(zlR1Row.getByRole('button', { name: '编辑' })).toBeVisible()

      // 通过接口建立一次同步导出拿到 export_id，再下载核验 .xlsx 含 R1 明文，后续用于验证停用后旧导出被拒
      const zlApi = await apiLogin(fullstack.backendURL, 'zhao_lei', PASSWORDS.zhaoLei, {
        mode: 'tenant',
        tenantId: seed.alphaTenantId,
      })
      const createExpRes = await fetch(`${fullstack.backendURL}/api/v1/tenant/users/exports`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${zlApi.accessToken}` },
        body: JSON.stringify({ scope: 'all_filtered' }),
      })
      expect([200, 201, 202]).toContain(createExpRes.status)
      const expCreated = (await createExpRes.json()) as { export_id: string }
      expect(expCreated.export_id).toBeTruthy()

      // 同步按钮也走 UI 导出验证 .xlsx 内容含 R1 明文
      await zlPage.getByRole('button', { name: '导出' }).click()
      const exportDialog = zlPage.getByRole('dialog')
      const [download] = await Promise.all([
        zlPage.waitForEvent('download'),
        exportDialog.getByRole('button', { name: '确认导出' }).click(),
      ])
      const rows = await readDownloadRows(download)
      expect(rows.some((r) => r.includes('R1') && r.includes('13800138001'))).toBe(true)
      await exportDialog.getByRole('button', { name: '完成' }).click()

      // 3. 管理员在第二后端实例（secondaryBaseURL）停用王芳成员关系
      await loginWithPassword(admin2Page, seed.adminUsername, PASSWORDS.adminA)
      await enterTenantFromSelectPage(admin2Page, TENANT_ALPHA_CODE)
      // 切换后立即直达员工页，第二实例首次加载页面模块后才会发出列表请求。
      const [employees] = await Promise.all([
        admin2Page.waitForResponse(
          (response) =>
            new URL(response.url()).pathname === '/api/v1/tenant/users/employees' &&
            response.request().method() === 'GET',
        ),
        admin2Page.goto('/system/users'),
      ])
      expect(employees.status()).toBe(200)
      const admin2Grid = admin2Page.getByRole('grid', { name: '员工列表' })
      await expect(admin2Grid).toBeVisible()
      await admin2Grid.getByRole('row', { name: 'SUBJ_WF' }).getByRole('button', { name: '停用' }).click()
      await admin2Page.getByRole('alertdialog').getByRole('button', { name: '确认停用' }).click()
      await expect(admin2Grid.getByRole('row', { name: 'SUBJ_WF' })).toContainText('已停用')

      // 4. 赵磊在主实例刷新 -> R1 立即消失，旧导出文件下载被拒
      await expect(async () => {
        await zlPage.reload()
        await expect(zlPage.getByRole('grid', { name: '员工列表' })).toBeVisible()
        await expect(zlPage.getByRole('grid', { name: '员工列表' }).getByRole('row', { name: 'R1' })).toHaveCount(0)
      }).toPass({ timeout: 15_000, intervals: [500] })

      const oldDownloadRes = await fetch(
        `${fullstack.backendURL}/api/v1/tenant/users/exports/${expCreated.export_id}/file`,
        { headers: { Authorization: `Bearer ${zlApi.accessToken}` } },
      )
      expect([403, 409]).toContain(oldDownloadRes.status)

      // 5. 管理员在第二实例恢复王芳 -> 王芳撤销旧 24h 委托 -> 新建 10 秒真实短时长委托 -> 等待自然到期
      await admin2Grid.getByRole('row', { name: 'SUBJ_WF' }).getByRole('button', { name: '启用' }).click()
      await admin2Page.getByRole('alertdialog').getByRole('button', { name: '确认启用' }).click()
      await expect(admin2Grid.getByRole('row', { name: 'SUBJ_WF' })).toContainText('正常')

      // 王芳重新登录（停用成员会撤销原租户会话）
      await loginWithPassword(wfPage, 'wang_fang', PASSWORDS.wangFang)
      await expect(wfPage).toHaveURL(/\/system\/users/)
      await wfPage.goto('/me/delegations')
      await expect(wfPage.getByRole('heading', { name: '我的委托' })).toBeVisible()
      const revokeBtn = wfPage.getByRole('button', { name: '撤销' }).first()
      await expect(revokeBtn).toBeVisible()
      await revokeBtn.click()
      await wfPage.getByRole('alertdialog').getByRole('button', { name: '确认' }).click()
      await expect(wfPage.locator('body')).toContainText('已撤销委托')

      // 建一条真实 10 秒到期的短时长委托（不引入任何测试时钟）
      await wfPage.getByRole('button', { name: '发起委托' }).click()
      const shortModal = wfPage.getByRole('dialog')
      await selectOptionByPartialText(shortModal.locator('#delegation-delegatee'), '赵磊')
      await shortModal.getByText('查看员工', { exact: false }).first().click()
      await fillProDateTimePicker(
        shortModal.locator('#delegation-ends-at'),
        formatShanghaiDateTimeLocalAfterSeconds(10),
      )
      await shortModal.locator('#delegation-reason').fill('真实短时长到期验证')
      await shortModal.getByRole('button', { name: '确认发起委托' }).click()
      await expect(wfPage.locator('body')).toContainText('发起权限委托')

      // 赵磊立即刷新可见 R1
      await zlPage.reload()
      await expect(zlPage.getByRole('grid', { name: '员工列表' }).getByRole('row', { name: 'R1' })).toBeVisible()

      // 真实等待到期后再次刷新 -> R1 不可见
      await expect(async () => {
        await zlPage.reload()
        await expect(zlPage.getByRole('grid', { name: '员工列表' })).toBeVisible()
        await expect(zlPage.getByRole('grid', { name: '员工列表' }).getByRole('row', { name: 'R1' })).toHaveCount(0)
      }).toPass({ timeout: 22_000, intervals: [1_500] })

      // 6. 核验租户审计含委托记录（委托人与被委托人）
      const adminApi = await apiLogin(fullstack.backendURL, seed.adminUsername, PASSWORDS.adminA, {
        mode: 'tenant',
        tenantId: seed.alphaTenantId,
      })
      const tenantAuditFrom = new Date(Date.now() - 3600_000).toISOString()
      const tenantAuditTo = new Date(Date.now() + 300_000).toISOString()
      const tenantAuditRes = await fetch(
        `${fullstack.backendURL}/api/v1/tenant/audit-events?occurred_from=${encodeURIComponent(tenantAuditFrom)}&occurred_to=${encodeURIComponent(tenantAuditTo)}&page_size=100`,
        {
          headers: { Authorization: `Bearer ${adminApi.accessToken}` },
        },
      )
      expect(tenantAuditRes.status).toBe(200)
      const auditJson = JSON.stringify(await tenantAuditRes.json())
      expect(auditJson).toContain('delegation')
      expect(auditJson).toContain('王芳')
      expect(auditJson).toContain('赵磊')
    } finally {
      await wangFangCtx.close()
      await zhaoLeiCtx.close()
      await secondaryAdminCtx.close()
    }
  })

  test('场景 4（跨层级补位、单租户管理员全量导出 #41 阻断与双管理员全量导出一次性下载）', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)

    // 先通过 CLI 新增第二名平台管理员 B，供跨层级复核批准（严禁同账号自审）
    adminBUsername = `plat_b_${RUN_TAG}`
    const createdB = await fullstack.createPlatformAdmin({
      username: adminBUsername,
      displayName: '平台管理员乙',
      email: `${adminBUsername}@example.com`,
    })

    const adminBCtx = await openFreshContext(browser, fullstack.baseURL)
    const adminACtx = await openFreshContext(browser, fullstack.baseURL)
    const chenJingCtx = await openFreshContext(browser, fullstack.baseURL)

    try {
      const adminBPage = await adminBCtx.newPage()
      const adminAPage = await adminACtx.newPage()
      const cjPage = await chenJingCtx.newPage()

      await loginAndCompleteFirstPasswordChange(adminBPage, {
        username: adminBUsername,
        initialPassword: createdB.initialPassword,
        newPassword: PASSWORDS.adminB,
      })
      await enterPlatformWorkspace(adminBPage)

      // 1. Beta 当前仅 1 名租户管理员（adminA）：尝试发起全量导出 -> #41 阻断提示
      await loginWithPassword(adminAPage, seed.adminUsername, PASSWORDS.adminA)
      await enterTenantFromSelectPage(adminAPage, TENANT_BETA_CODE)
      await adminAPage.goto('/system/approvals')
      await expect(adminAPage.getByRole('heading', { name: '租户高危审批中心' })).toBeVisible()
      await adminAPage.getByRole('button', { name: '申请全量导出' }).click()
      const blockedModal = adminAPage.getByRole('dialog')
      await blockedModal.locator('textarea').fill('单管理员尝试全量导出')
      await blockedModal.getByRole('button', { name: '提交全量导出审批' }).click()
      await expect(blockedModal).toContainText('仅有 1 名可用租户管理员')
      await blockedModal.getByRole('button', { name: '取消' }).click()

      // 2. 在 Beta 为陈静（SUBJ_CJ_B）授予 tenant_admin -> 被引导发起跨层级复核审批单
      await adminAPage.goto('/system/users')
      const betaGrid = adminAPage.getByRole('grid', { name: '员工列表' })
      await expect(betaGrid).toBeVisible()
      await betaGrid.getByRole('row', { name: 'SUBJ_CJ_B' }).getByRole('button', { name: '详情' }).click()
      const empDrawer = adminAPage.getByRole('dialog')
      await selectOptionByPartialText(empDrawer.locator('#assign-department-select'), '黄金验收租户乙')
      await selectOptionByPartialText(empDrawer.locator('#assign-role-select'), '租户管理员')
      await empDrawer.getByRole('button', { name: '添加分配' }).click()
      await expect(empDrawer).toContainText('授予租户管理员需走高危审批')
      await empDrawer.getByTestId('open-grant-tenant-admin-approval-btn').click()

      const grantModal = adminAPage.getByRole('dialog').last()
      await grantModal.locator('textarea').fill('Beta 补位第二名租户管理员')
      await grantModal.getByRole('button', { name: '提交授权审批' }).click()
      await expect(grantModal).toContainText('高危审批单已提交')
      await grantModal.getByRole('button', { name: '留在当前页' }).click()

      // 3. 平台管理员 B 在平台审批中心看到跨层级补位单并批准执行
      await adminBPage.goto('/platform/approvals?tab=to_review')
      await dismissImportantReminder(adminBPage)
      const crossRow = adminBPage
        .getByRole('row')
        .filter({ hasText: /跨层级平台复核/ })
        .first()
      await expect(crossRow).toBeVisible()
      await crossRow.getByRole('button', { name: '去审批' }).click()
      const detailDrawer = adminBPage.getByRole('dialog')
      await detailDrawer.getByRole('button', { name: '批准并执行' }).click()
      await adminBPage.getByRole('alertdialog').getByRole('button', { name: '确认批准' }).click()
      await expect(adminBPage.locator('body')).toContainText('已批准高危审批单并完成执行')

      // 4. 陈静完成首登改密进入 Beta -> 拥有租户管理员全套菜单
      await loginAndCompleteFirstPasswordChange(cjPage, {
        username: 'chen_jing',
        initialPassword: seed.initialPasswords.chen_jing,
        newPassword: PASSWORDS.chenJing,
      })
      await enterTenantFromSelectPage(cjPage, TENANT_BETA_CODE)
      const cjNav = cjPage.getByRole('navigation', { name: '租户工作区导航' })
      await ensureSidebarGroupExpanded(cjNav, '权限与访问治理')
      await ensureSidebarGroupExpanded(cjNav, '安全与审计')
      await expect(cjNav).toContainText('角色权限')
      await expect(cjNav).toContainText('高危审批')
      await expect(cjNav).toContainText('排障授权')

      // 5. Beta 现已有双租户管理员 -> adminA 发起全量导出 -> 陈静批准 -> adminA 下载一次成功，二次被拒
      await adminAPage.goto('/system/approvals')
      await adminAPage.getByRole('button', { name: '申请全量导出' }).click()
      const exportReqModal = adminAPage.getByRole('dialog')
      await exportReqModal.locator('textarea').fill('Beta 季度全量员工归档导出')
      await exportReqModal.getByRole('button', { name: '提交全量导出审批' }).click()
      await expect(exportReqModal).toContainText('高危审批单已提交')
      await exportReqModal.getByRole('button', { name: '留在当前页' }).click()
      await adminAPage.goto('/system/approvals?tab=all')
      await expect(adminAPage.locator('body')).toContainText('租户双人复核')

      // 陈静在租户审批中心批准
      await cjPage.goto('/system/approvals?tab=to_review')
      await dismissImportantReminder(cjPage)
      const fullExpRow = cjPage
        .getByRole('row')
        .filter({ hasText: /租户全量归档导出/ })
        .first()
      await expect(fullExpRow).toBeVisible()
      await fullExpRow.getByRole('button', { name: '去审批' }).click()
      await cjPage.getByRole('dialog').getByRole('button', { name: '批准并执行' }).click()
      await cjPage.getByRole('alertdialog').getByRole('button', { name: '确认批准' }).click()
      await expect(cjPage.locator('body')).toContainText('已批准高危审批单并完成执行')

      // adminA 打开已执行的全量导出审批单详情，等待导出就绪并下载一次
      await adminAPage.goto('/system/approvals?tab=initiated')
      await adminAPage
        .getByRole('row')
        .filter({ hasText: /租户全量归档导出/ })
        .first()
        .getByRole('button', { name: '查看详情' })
        .click()
      const dlDrawer = adminAPage.getByRole('dialog')
      const dlBtn = dlDrawer.getByTestId('archive-export-download-btn')
      await expect(dlBtn).toBeVisible()
      await expect(async () => {
        if (await dlBtn.isDisabled()) {
          await dlDrawer.getByRole('button', { name: '刷新状态' }).click()
        }
        await expect(dlBtn).toBeEnabled()
      }).toPass({ timeout: 25_000, intervals: [1_000] })

      const [archiveDownload] = await Promise.all([
        adminAPage.waitForEvent('download'),
        dlDrawer.getByTestId('archive-export-download-btn').click(),
      ])
      const archiveRows = await readDownloadRows(archiveDownload)
      // 含表头 + R4 等 Beta 成员行，且 R4 手机号为明文（租户管理员全范围明文）
      expect(archiveRows.length).toBeGreaterThanOrEqual(3)
      expect(archiveRows.some((r) => r.includes('R4') && r.includes('13900139004'))).toBe(true)

      // 刷新详情后应显示已完成一次性下载，且直接调下载接口返 409 EXPORT_STALE
      await expect(dlDrawer).toContainText('已完成一次性下载')

      const adminBetaApi = await apiLogin(fullstack.backendURL, seed.adminUsername, PASSWORDS.adminA, {
        mode: 'tenant',
        tenantId: seed.betaTenantId,
      })
      const listAppRes = await fetch(`${fullstack.backendURL}/api/v1/tenant/approvals?page_size=20`, {
        headers: { Authorization: `Bearer ${adminBetaApi.accessToken}` },
      })
      const listAppBody = (await listAppRes.json()) as {
        items: Array<{ action: string; export_download?: { export_id: string } | null }>
      }
      const exportId = listAppBody.items.find((it) => it.action === 'tenant_full_export')?.export_download?.export_id
      expect(exportId).toBeTruthy()
      const secondDownloadRes = await fetch(
        `${fullstack.backendURL}/api/v1/tenant/users/exports/${String(exportId)}/file`,
        { headers: { Authorization: `Bearer ${adminBetaApi.accessToken}` } },
      )
      expect(secondDownloadRes.status).toBe(409)
      const secondErr = (await secondDownloadRes.json()) as { code: string }
      expect(secondErr.code).toBe('EXPORT_STALE')
    } finally {
      await adminBCtx.close()
      await adminACtx.close()
      await chenJingCtx.close()
    }
  })

  test('场景 5（自审拦截、24h 改密窗口拦截与第三名平台管理员正常批准封禁）', async ({ browser, fullstack }) => {
    test.setTimeout(90_000)

    adminCUsername = `plat_c_${RUN_TAG}`
    const createdC = await fullstack.createPlatformAdmin({
      username: adminCUsername,
      displayName: '平台管理员丙',
      email: `${adminCUsername}@example.com`,
    })

    const adminACtx = await openFreshContext(browser, fullstack.baseURL)
    const adminBCtx = await openFreshContext(browser, fullstack.baseURL)
    const adminCCtx = await openFreshContext(browser, fullstack.baseURL)
    const bannedCtx = await openFreshContext(browser, fullstack.baseURL)

    try {
      const adminAPage = await adminACtx.newPage()
      const adminBPage = await adminBCtx.newPage()
      const adminCPage = await adminCCtx.newPage()

      await loginAndCompleteFirstPasswordChange(adminCPage, {
        username: adminCUsername,
        initialPassword: createdC.initialPassword,
        newPassword: PASSWORDS.adminC,
      })
      await enterPlatformWorkspace(adminCPage)

      // 1. A 在平台管理员页为 B 重置密码（落在发起前 24h 窗口内）
      await loginWithPassword(adminAPage, seed.adminUsername, PASSWORDS.adminA)
      await enterPlatformWorkspace(adminAPage)
      await adminAPage.goto('/platform/admins')
      const bRow = adminAPage.getByRole('row').filter({ hasText: adminBUsername })
      await expect(bRow).toBeVisible()
      await bRow.getByRole('button', { name: '重置密码' }).click()
      const resetDialog = adminAPage.getByRole('alertdialog')
      await resetDialog.getByRole('button', { name: '确认重置' }).click()
      const tempPwdEl = adminAPage.getByTestId('temporary-password-value')
      await expect(tempPwdEl).toBeVisible()
      const tempPwdForB = (await tempPwdEl.textContent())?.trim() ?? ''
      expect(tempPwdForB.length).toBeGreaterThanOrEqual(12)
      await adminAPage.getByRole('dialog').getByRole('button', { name: '我已保存，关闭' }).click()

      // B 使用新临时密码完成改密并进入平台
      await loginAndCompleteFirstPasswordChange(adminBPage, {
        username: adminBUsername,
        initialPassword: tempPwdForB,
        newPassword: PASSWORDS.adminBReset,
      })
      await enterPlatformWorkspace(adminBPage)

      // 2. A 在平台账号页申请封禁 golden_r3
      await adminAPage.goto('/platform/accounts')
      await expect(adminAPage.getByRole('heading', { name: '平台账号管理' })).toBeVisible()
      await adminAPage.getByPlaceholder('用户名 / 姓名 / 邮箱').fill('golden_r3')
      await adminAPage.getByRole('button', { name: '查询' }).click()
      const r3Row = adminAPage.getByRole('row').filter({ hasText: 'golden_r3' })
      await expect(r3Row).toBeVisible()
      await r3Row.getByRole('button', { name: '申请封禁' }).click()
      const banModal = adminAPage.getByRole('dialog')
      await banModal.locator('textarea').fill('安全风控：封禁测试账号 golden_r3')
      await banModal.getByRole('button', { name: '提交封禁审批' }).click()
      await expect(banModal).toContainText('高危审批单已提交')
      await banModal.getByRole('button', { name: '前往高危审批中心' }).click()

      // 3. A 自审拦截：UI 无批准按钮，直调接口返 APPROVAL_SELF_REVIEW
      await adminAPage.goto('/platform/approvals?tab=all')
      const aBanRow = adminAPage.getByRole('row').filter({ hasText: 'golden_r3' })
      await expect(aBanRow).toBeVisible()
      await aBanRow.getByRole('button', { name: '查看详情' }).click()
      const aDetail = adminAPage.getByRole('dialog')
      await expect(aDetail.getByTestId('cannot-approve-notice')).toContainText('严禁自审')
      await expect(aDetail.getByRole('button', { name: '批准并执行' })).toHaveCount(0)

      const apiA = await apiLogin(fullstack.backendURL, seed.adminUsername, PASSWORDS.adminA, { mode: 'platform' })
      const listRes = await fetch(`${fullstack.backendURL}/api/v1/platform/approvals?page_size=20`, {
        headers: { Authorization: `Bearer ${apiA.accessToken}` },
      })
      const listJson = (await listRes.json()) as {
        items: Array<{ approval_id: string; action: string; version: number; status: string }>
      }
      const banItem = listJson.items.find((it) => it.action === 'ban_platform_account' && it.status === 'pending')
      expect(banItem).toBeDefined()
      const selfApproveRes = await fetch(
        `${fullstack.backendURL}/api/v1/platform/approvals/${String(banItem?.approval_id)}/approve`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${apiA.accessToken}` },
          body: JSON.stringify({ version: banItem?.version ?? 1 }),
        },
      )
      expect(selfApproveRes.status).toBe(403)
      const selfErr = (await selfApproveRes.json()) as { code: string }
      expect(selfErr.code).toBe('APPROVAL_SELF_REVIEW')

      // 4. B 24h 改密窗口拦截：UI 显示原因且无批准按钮
      await adminBPage.goto('/platform/approvals?tab=all')
      await dismissImportantReminder(adminBPage)
      const bBanRow = adminBPage.getByRole('row').filter({ hasText: 'golden_r3' })
      await expect(bBanRow).toBeVisible()
      await bBanRow.getByRole('button', { name: '查看详情' }).click()
      const bDetail = adminBPage.getByRole('dialog')
      await expect(bDetail.getByTestId('cannot-approve-notice')).toContainText('24 小时')
      await expect(bDetail.getByRole('button', { name: '批准并执行' })).toHaveCount(0)

      // 5. 无此历史的 C 批准成功 -> golden_r3 登录被封禁拦截
      await adminCPage.goto('/platform/approvals?tab=to_review')
      await dismissImportantReminder(adminCPage)
      const cBanRow = adminCPage.getByRole('row').filter({ hasText: 'golden_r3' })
      await expect(cBanRow).toBeVisible()
      await cBanRow.getByRole('button', { name: '去审批' }).click()
      await adminCPage.getByRole('dialog').getByRole('button', { name: '批准并执行' }).click()
      await adminCPage.getByRole('alertdialog').getByRole('button', { name: '确认批准' }).click()
      await expect(adminCPage.locator('body')).toContainText('已批准高危审批单并完成执行')

      const bannedPage = await bannedCtx.newPage()
      await loginWithPassword(bannedPage, 'golden_r3', seed.initialPasswords.golden_r3)
      await expect(bannedPage.locator('body')).toContainText('该账号已被封禁')
    } finally {
      await adminACtx.close()
      await adminBCtx.close()
      await adminCCtx.close()
      await bannedCtx.close()
    }
  })

  test('场景 6（排障授权真实短时长到期自动失效、主动撤销与只读/路由边界拦截）', async ({ browser, fullstack }) => {
    test.setTimeout(100_000)

    const tenantAdminCtx = await openFreshContext(browser, fullstack.baseURL)
    const supportAdminCtx = await openFreshContext(browser, fullstack.baseURL)

    try {
      const taPage = await tenantAdminCtx.newPage()
      const saPage = await supportAdminCtx.newPage()

      // 提前登录平台管理员 C，确保创建 18 秒短时长排障授权后立即进入
      await loginWithPassword(saPage, adminCUsername, PASSWORDS.adminC)
      await enterPlatformWorkspace(saPage)

      await loginWithPassword(taPage, seed.adminUsername, PASSWORDS.adminA)
      await enterTenantFromSelectPage(taPage, TENANT_ALPHA_CODE)
      await taPage.goto('/system/support-access')
      await expect(taPage.getByRole('heading', { name: '平台排障限时授权' })).toBeVisible()

      // 1. 发起一条 18 秒真实短时长只读排障授权给平台管理员 C（仅 user:employee:read）
      await taPage.getByRole('button', { name: '发起排障授权' }).click()
      const createDrawer = taPage.getByRole('dialog')
      await selectOptionByPartialText(createDrawer.locator('#support-admin-select'), adminCUsername)
      await createDrawer.getByText('查看员工', { exact: true }).click()
      await fillProDateTimePicker(
        createDrawer.locator('#support-expires-at'),
        formatShanghaiDateTimeLocalAfterSeconds(18),
      )
      await createDrawer.locator('#support-reason').fill('E2E 限时只读排障验证')
      await createDrawer.getByRole('button', { name: '确认授权' }).click()
      await expect(taPage.locator('body')).toContainText('授予限时排障权限')

      // 2. 平台管理员 C 从“我的排障授权”进入排障模式
      await saPage.goto('/platform/support-access')
      await expect(saPage.getByRole('heading', { name: '我的排障授权' })).toBeVisible()
      await saPage.getByRole('button', { name: '进入排障' }).first().click()

      // 3. 核验全局排障横幅、倒计时、菜单受限、手机号脱敏与写按钮隐藏
      await expect(saPage.getByTestId('support-session-banner')).toBeVisible()
      await expect(saPage.getByTestId('support-session-countdown')).toBeVisible()
      const nav = saPage.getByRole('navigation', { name: '租户工作区导航' })
      await expect(nav).toContainText('用户管理')
      await expect(nav).not.toContainText('高危审批')
      await expect(nav).not.toContainText('用户组')
      await expect(nav).not.toContainText('角色权限')

      await saPage.goto('/system/users')
      const saGrid = saPage.getByRole('grid', { name: '员工列表' })
      await expect(saGrid).toBeVisible()
      const r1Row = saGrid.getByRole('row', { name: 'R1' })
      await expect(r1Row).toContainText('138****8001')
      await expect(r1Row).not.toContainText('13800138001')
      await expect(saPage.getByRole('button', { name: '新建员工' })).toHaveCount(0)
      await expect(saPage.getByRole('button', { name: '导出' })).toHaveCount(0)

      // 4. 在用户管理页等待真实到期，刷新操作或 SSE 校准应回到选择页并提示“排障授权已结束”
      await expect(async () => {
        if (!saPage.url().includes('/select-tenant')) {
          const refreshBtn = saPage.getByRole('button', { name: '刷新' })
          if ((await refreshBtn.count()) > 0 && (await refreshBtn.isVisible())) {
            await refreshBtn.click({ timeout: 1_000 }).catch(() => undefined)
          }
        }
        await expect(saPage).toHaveURL(/\/select-tenant/, { timeout: 1_500 })
      }).toPass({ timeout: 28_000, intervals: [1_000] })
      await expect(saPage.locator('body')).toContainText('排障授权已结束')

      // 5. 再建一条授权 -> 进入后由租户管理员主动撤销 -> 下一次页内操作立即回选择页并提示“排障授权已结束”
      await taPage.reload()
      await taPage.getByRole('button', { name: '发起排障授权' }).click()
      const createDrawer2 = taPage.getByRole('dialog')
      await selectOptionByPartialText(createDrawer2.locator('#support-admin-select'), adminCUsername)
      await createDrawer2.getByText('查看员工', { exact: true }).click()
      await fillProDateTimePicker(
        createDrawer2.locator('#support-expires-at'),
        formatShanghaiDateTimeLocalAfterSeconds(600),
      )
      await createDrawer2.locator('#support-reason').fill('E2E 主动撤销排障验证')
      await createDrawer2.getByRole('button', { name: '确认授权' }).click()
      await expect(taPage.locator('body')).toContainText('授予限时排障权限')

      await enterPlatformWorkspace(saPage)
      await saPage.goto('/platform/support-access')
      await saPage.getByRole('button', { name: '进入排障' }).first().click()
      await expect(saPage.getByTestId('support-session-banner')).toBeVisible()
      await saPage.goto('/system/users')
      await expect(saPage.getByRole('grid', { name: '员工列表' })).toBeVisible()

      // 两次授权均仅可查看员工。在主动撤销前检查直达路由，避免多次整页加载与 18 秒到期竞争。
      for (const blockedPath of ['/system/approvals', '/system/groups', '/me/delegations']) {
        await saPage.goto(blockedPath)
        await expect(saPage.getByRole('heading', { name: '无权限访问' })).toBeVisible()
        await expect(saPage.getByTestId('support-session-banner')).toBeVisible()
      }
      await saPage.goto('/system/users')
      await expect(saPage.getByRole('grid', { name: '员工列表' })).toBeVisible()

      // 租户管理员撤销
      await taPage.getByRole('button', { name: '撤销' }).first().click()
      await taPage.getByRole('alertdialog').getByRole('button', { name: '确认撤销' }).click()
      await expect(taPage.locator('body')).toContainText('已撤销平台管理员')

      // 排障会话下一次页内操作即回选择页并提示“排障授权已结束”
      await expect(async () => {
        if (!saPage.url().includes('/select-tenant')) {
          const refreshBtn = saPage.getByRole('button', { name: '刷新' })
          if ((await refreshBtn.count()) > 0 && (await refreshBtn.isVisible())) {
            await refreshBtn.click({ timeout: 1_000 }).catch(() => undefined)
          }
        }
        await expect(saPage).toHaveURL(/\/(select-tenant|login)/, { timeout: 1_500 })
      }).toPass({ timeout: 15_000, intervals: [800] })
      await expect(saPage.locator('body')).toContainText(/排障授权已结束|当前会话已失效/)
    } finally {
      await tenantAdminCtx.close()
      await supportAdminCtx.close()
    }
  })

  test('场景 7（全菜单权限扫描 + 权限治理全部页面亮暗主题零控制台错误）', async ({ browser, fullstack }) => {
    test.setTimeout(90_000)

    const governanceTenantPaths = [
      '/system/groups',
      '/system/temporary-grants',
      '/system/sod-rules',
      '/system/permission-templates',
      '/system/permission-holders',
      '/system/approvals',
      '/system/support-access',
    ] as const

    // 1. 无权限治理权限的低权限账号（org_only_viewer）：侧栏不显示权限治理菜单，直达 URL 显示“无权限访问”
    const lowCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await lowCtx.newPage()
      await loginAndCompleteFirstPasswordChange(page, {
        username: 'org_only_viewer',
        initialPassword: seed.initialPasswords.org_only_viewer,
        newPassword: PASSWORDS.orgOnlyViewer,
      })
      await expect(page).toHaveURL(/\/system\//)

      const nav = page.getByRole('navigation', { name: '租户工作区导航' })
      for (const hiddenMenu of [
        '用户组',
        '临时授权与委托',
        '职责分离',
        '权限模板',
        '权限反查',
        '高危审批',
        '排障授权',
      ]) {
        await expect(nav).not.toContainText(hiddenMenu)
      }
      for (const path of governanceTenantPaths) {
        await page.goto(path)
        await expect(page.getByRole('heading', { name: '无权限访问' })).toBeVisible()
      }
    } finally {
      await lowCtx.close()
    }

    // 2. 管理员遍历全部权限治理租户与平台页面，覆盖亮色与暗色主题，零 console.error 与 pageerror
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await adminCtx.newPage()

      await loginWithPassword(page, seed.adminUsername, PASSWORDS.adminA)
      await enterTenantFromSelectPage(page, TENANT_ALPHA_CODE)

      // 登录后开始记录，排除未登录态 /login 首次探测 refresh 的预期 401
      const { pageErrors, consoleErrors } = trackBrowserErrors(page)

      const tenantPages = [...governanceTenantPaths, '/me/delegations']
      for (const path of tenantPages) {
        await page.goto(path)
        await expect(page.getByRole('heading').first()).toBeVisible()
        await expect(page.getByRole('heading', { name: '无权限访问' })).toHaveCount(0)
        // 验证亮暗主题切换均无控制台错误
        await page.getByRole('button', { name: '切换至暗色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
        await page.getByRole('button', { name: '切换至亮色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')
      }

      // 切换平台工作区遍历权限治理平台三页（亮暗模式）
      await page.goto('/select-tenant')
      await enterPlatformWorkspace(page)
      const platformPages = ['/platform/accounts', '/platform/approvals', '/platform/support-access']
      for (const path of platformPages) {
        await page.goto(path)
        await expect(page.getByRole('heading').first()).toBeVisible()
        await expect(page.getByRole('heading', { name: '无权限访问' })).toHaveCount(0)
        await page.getByRole('button', { name: '切换至暗色模式' }).click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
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
