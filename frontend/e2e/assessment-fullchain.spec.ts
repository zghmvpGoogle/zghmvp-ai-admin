import { spawnSync } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  expect,
  request as playwrightRequest,
  test as base,
  type APIRequestContext,
  type Browser,
  type BrowserContext,
  type Locator,
  type Page,
} from '@playwright/test'

import { startFullstackEnv, type FullstackEnv, type OrgAuthGoldenSeedResult } from './support/fullstack-harness'
import { clickSidebarMenuLink, selectProOptionByText } from './support/ui-helpers'

const E2E_DIR = dirname(fileURLToPath(import.meta.url))
const BACKEND_DIR = resolve(E2E_DIR, '..', '..', 'backend')

interface ExternalBizDbInfo {
  host: string
  port: number
  databaseName: string
  username: string
  password: string
}

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_v2as',
        startWorker: true,
        startMockAiProvider: true,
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
const TENANT_ALPHA_CODE = `e2e_v2as_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_v2as_b_${RUN_TAG}`

const PASSWORDS = {
  admin: `Admin!V2As2026#${RUN_TAG}`,
  platB: `PlatB!V2As2026#${RUN_TAG}`,
  wangFang: `WangF!V2As2026#${RUN_TAG}`,
  mgrS1: `MgrS1!V2As2026#${RUN_TAG}`,
  mgrS2: `MgrS2!V2As2026#${RUN_TAG}`,
} as const

const MOCK_DUMMY_API_KEY = 'mock-e2e-v2-assessment-key-5678'
const SCHEME_CODE = 'e2e_sales_monthly'
const SCHEME_NAME = 'E2E 销售月度考核方案'
const MONTH_1 = '2026-10'
const MONTH_2 = '2026-11'
const TRANSFER_EMP_NO = 'V2_E2E_TR'
const TRANSFER_EMP_NAME = '韩调岗'

function requireValue<T>(value: T | null | undefined, label: string): T {
  if (value === null || value === undefined || value === '') {
    throw new Error(`缺少必需运行值：${label}`)
  }
  return value
}

function requireTestPgAdminUrl(): string {
  const url = process.env.TEST_POSTGRES_ADMIN_URL?.trim()
  if (!url) {
    throw new Error('缺少 TEST_POSTGRES_ADMIN_URL 环境变量，无法创建 E2E 外部业务测试库')
  }
  return url
}

function createExternalBizDatabase(runTag: string): ExternalBizDbInfo {
  const adminUrl = requireTestPgAdminUrl()
  const dbName = `e2e_biz_assess_${runTag}`
  const roUser = `e2e_biz_as_ro_${runTag}`
  const roPass = `BizAssessPass#${runTag}88`
  const pyCode = `
import json, sys
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

admin_url = make_url(sys.argv[1])
db_name, ro_user, ro_pass, tr_emp = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
eng = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
try:
    with eng.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        conn.execute(text(f'DROP ROLE IF EXISTS "{ro_user}"'))
        conn.execute(text(f"CREATE ROLE \\"{ro_user}\\" LOGIN PASSWORD '{ro_pass}'"))
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
finally:
    eng.dispose()

biz_eng = create_engine(admin_url.set(database=db_name), poolclass=NullPool)
try:
    with biz_eng.begin() as conn:
        conn.execute(text("""
            CREATE TABLE monthly_sales_metrics (
                assessment_month VARCHAR(7) NOT NULL,
                employee_no VARCHAR(32) NOT NULL,
                department_code VARCHAR(32) NOT NULL,
                sales_actual DOUBLE PRECISION NOT NULL,
                sales_target DOUBLE PRECISION NOT NULL,
                collection_amount DOUBLE PRECISION NOT NULL,
                invoice_amount DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (assessment_month, employee_no)
            )
        """))
        rows = [
            # 2026-10: tr_emp 归属 sales_1
            ("2026-10", "R1", "sales_1", 110.0, 100.0, 96.0, 100.0),
            ("2026-10", "SUBJ_ZM", "sales_1", 80.0, 100.0, 80.0, 100.0),
            ("2026-10", tr_emp, "sales_1", 95.0, 100.0, 90.0, 100.0),
            ("2026-10", "R2", "sales_2", 100.0, 100.0, 92.0, 100.0),
            ("2026-10", "SUBJ_ZL", "sales_2", 72.0, 100.0, 75.0, 100.0),
            ("2026-10", "R3", "finance", 90.0, 100.0, 95.0, 100.0),
            # 2026-11: tr_emp 调岗后归属 sales_2
            ("2026-11", "R1", "sales_1", 115.0, 100.0, 96.0, 100.0),
            ("2026-11", "SUBJ_ZM", "sales_1", 85.0, 100.0, 82.0, 100.0),
            ("2026-11", tr_emp, "sales_2", 105.0, 100.0, 96.0, 100.0),
            ("2026-11", "R2", "sales_2", 95.0, 100.0, 96.0, 100.0),
            ("2026-11", "SUBJ_ZL", "sales_2", 80.0, 100.0, 88.0, 100.0),
            ("2026-11", "R3", "finance", 92.0, 100.0, 95.0, 100.0),
        ]
        for r in rows:
            conn.execute(
                text("""
                    INSERT INTO monthly_sales_metrics (
                        assessment_month, employee_no, department_code,
                        sales_actual, sales_target, collection_amount, invoice_amount
                    ) VALUES (:m, :e, :d, :sa, :st, :ca, :ia)
                """),
                {"m": r[0], "e": r[1], "d": r[2], "sa": r[3], "st": r[4], "ca": r[5], "ia": r[6]},
            )
        conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{ro_user}"'))
        conn.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{ro_user}"'))
finally:
    biz_eng.dispose()

print(json.dumps({
    "host": admin_url.host or "127.0.0.1",
    "port": int(admin_url.port or 5432),
    "databaseName": db_name,
    "username": ro_user,
    "password": ro_pass,
}))
`
  const res = spawnSync('uv', ['run', 'python', '-c', pyCode, adminUrl, dbName, roUser, roPass, TRANSFER_EMP_NO], {
    cwd: BACKEND_DIR,
    encoding: 'utf8',
    timeout: 30_000,
  })
  if (res.status !== 0) {
    throw new Error(`创建外部业务测试库失败: ${res.stderr || res.stdout}`)
  }
  return JSON.parse(res.stdout.trim()) as ExternalBizDbInfo
}

function dropExternalBizDatabase(info: ExternalBizDbInfo | null): void {
  if (!info) {
    return
  }
  const adminUrl = process.env.TEST_POSTGRES_ADMIN_URL?.trim()
  if (!adminUrl) {
    return
  }
  const pyCode = `
import sys
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

admin_url = make_url(sys.argv[1])
db_name, ro_user = sys.argv[2], sys.argv[3]
eng = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
try:
    with eng.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        conn.execute(text(f'DROP ROLE IF EXISTS "{ro_user}"'))
finally:
    eng.dispose()
`
  spawnSync('uv', ['run', 'python', '-c', pyCode, adminUrl, info.databaseName, info.username], {
    cwd: BACKEND_DIR,
    encoding: 'utf8',
    timeout: 30_000,
  })
}

async function openFreshContext(browser: Browser, baseURL: string): Promise<BrowserContext> {
  return browser.newContext({
    baseURL,
    viewport: { width: 1280, height: 800 },
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    acceptDownloads: true,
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

async function apiLogin(
  api: APIRequestContext,
  backendURL: string,
  input: { login: string; password: string },
): Promise<{ accessToken: string; nextStep: string }> {
  const res = await api.post(`${backendURL}/api/v1/session/login`, {
    data: { login: input.login, password: input.password },
  })
  expect(res.status(), `API 登录失败: ${input.login}`).toBe(200)
  const json = (await res.json()) as { access_token: string; next_step: string }
  return { accessToken: json.access_token, nextStep: json.next_step }
}

async function apiChangeInitialPassword(
  backendURL: string,
  input: { login: string; initialPassword: string; newPassword: string },
): Promise<string> {
  const api = await playwrightRequest.newContext()
  try {
    const loginRes = await apiLogin(api, backendURL, { login: input.login, password: input.initialPassword })
    if (loginRes.nextStep !== 'password_change') {
      return loginRes.accessToken
    }
    const pwdRes = await api.post(`${backendURL}/api/v1/session/password`, {
      headers: { Authorization: `Bearer ${loginRes.accessToken}` },
      data: {
        current_password: input.initialPassword,
        new_password: input.newPassword,
        new_password_confirm: input.newPassword,
      },
    })
    expect(pwdRes.status(), `API 首登改密失败: ${input.login}`).toBe(200)
    const json = (await pwdRes.json()) as { access_token: string }
    return json.access_token
  } finally {
    await api.dispose()
  }
}

async function apiEnterPlatform(api: APIRequestContext, backendURL: string, token: string): Promise<string> {
  const res = await api.post(`${backendURL}/api/v1/session/platform`, {
    headers: { Authorization: `Bearer ${token}` },
  })
  expect(res.status()).toBe(200)
  const json = (await res.json()) as { access_token: string }
  return json.access_token
}

async function apiEnterTenant(
  api: APIRequestContext,
  backendURL: string,
  token: string,
  tenantId: string,
): Promise<string> {
  const res = await api.post(`${backendURL}/api/v1/session/tenant`, {
    headers: { Authorization: `Bearer ${token}` },
    data: { tenant_id: tenantId },
  })
  expect(res.status()).toBe(200)
  const json = (await res.json()) as { access_token: string }
  return json.access_token
}

async function uiLoginAndEnterTenant(
  page: Page,
  input: { username: string; password: string; tenantCode: string },
): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible({ timeout: 15_000 })
  await page.getByPlaceholder('请输入用户名或邮箱').fill(input.username)
  await page.getByPlaceholder('请输入密码').fill(input.password)
  await page.getByRole('button', { name: '登录' }).click()

  const tenantHeader = page.getByTestId('tenant-header-name')
  const selectHeading = page.getByRole('heading', { name: '选择工作区' })
  await expect(tenantHeader.or(selectHeading)).toBeVisible({ timeout: 15_000 })
  if (await selectHeading.isVisible()) {
    await page.getByRole('button', { name: new RegExp(input.tenantCode) }).click()
    await expect(tenantHeader).toBeVisible({ timeout: 15_000 })
  }
}

async function selectProMonth(page: Page, trigger: Locator, yearMonth: string): Promise<void> {
  const match = /^(\d{4})-(0[1-9]|1[0-2])$/.exec(yearMonth)
  if (!match) {
    throw new Error(`无效月份格式：${yearMonth}`)
  }
  const targetYear = Number(match[1])
  const targetMonth = Number(match[2])

  await expect(trigger).toBeVisible({ timeout: 10_000 })
  await trigger.click()
  const popoverDialog = page
    .getByRole('dialog')
    .filter({ has: page.getByRole('button', { name: '上一年' }) })
    .last()
  await expect(popoverDialog).toBeVisible({ timeout: 5_000 })

  for (let i = 0; i < 10; i += 1) {
    const yearText =
      (await popoverDialog
        .locator('span', { hasText: /^\d{4}年$/ })
        .first()
        .textContent()) ?? ''
    const currentYear = Number(yearText.replace('年', '').trim())
    if (currentYear === targetYear) {
      break
    }
    if (currentYear > targetYear) {
      await popoverDialog.getByRole('button', { name: '上一年' }).click()
    } else {
      await popoverDialog.getByRole('button', { name: '下一年' }).click()
    }
  }

  await popoverDialog.getByRole('button', { name: `${String(targetMonth)}月`, exact: true }).click()
  await expect(popoverDialog).toBeHidden({ timeout: 5_000 })
}

async function dismissImportantReminderIfPresent(page: Page): Promise<void> {
  const dialog = page.getByTestId('important-reminder-dialog')
  for (let i = 0; i < 5; i += 1) {
    const visible = await dialog.isVisible().catch(() => false)
    if (!visible) {
      if (i === 0) {
        const appeared = await dialog
          .waitFor({ state: 'visible', timeout: 1_500 })
          .then(() => true)
          .catch(() => false)
        if (!appeared) break
      } else {
        break
      }
    }
    await dialog.getByRole('button', { name: '我知道了' }).click()
    await expect(dialog).toBeHidden({ timeout: 5_000 })
  }
}

async function waitForPageSettled(page: Page): Promise<void> {
  await page.waitForLoadState('domcontentloaded')
  await page
    .getByTestId('route-pending-fallback')
    .waitFor({ state: 'hidden', timeout: 15_000 })
    .catch(() => undefined)
  for (let i = 0; i < 2; i += 1) {
    const loading = page.getByText(/正在加载/).first()
    if (await loading.isVisible().catch(() => false)) {
      await loading.waitFor({ state: 'hidden', timeout: 15_000 }).catch(() => undefined)
    }
    await page.waitForTimeout(150)
  }
}

async function assertModalCenteredWithinViewport(page: Page, dialogLocator: Locator, label: string): Promise<void> {
  await expect(dialogLocator).toBeVisible({ timeout: 10_000 })
  await page.waitForTimeout(180)
  const viewport = page.viewportSize()
  if (!viewport) {
    throw new Error('缺少 viewport 尺寸')
  }
  const box = await dialogLocator.boundingBox()
  expect(box, `${label}: 弹窗应具有可见几何框`).not.toBeNull()
  if (!box) return

  const centerX = box.x + box.width / 2
  const centerY = box.y + box.height / 2
  const expectedCenterX = viewport.width / 2
  const expectedCenterY = viewport.height / 2

  expect(Math.abs(centerX - expectedCenterX), `${label}: 弹窗应水平居中`).toBeLessThanOrEqual(24)
  expect(Math.abs(centerY - expectedCenterY), `${label}: 弹窗应垂直居中`).toBeLessThanOrEqual(48)
  expect(box.x, `${label}: 弹窗左侧不应越界`).toBeGreaterThanOrEqual(-2)
  expect(box.y, `${label}: 弹窗顶部不应越界`).toBeGreaterThanOrEqual(-2)
  expect(box.x + box.width, `${label}: 弹窗右侧不应越界`).toBeLessThanOrEqual(viewport.width + 2)
  expect(box.y + box.height, `${label}: 弹窗底部不应越界裁剪`).toBeLessThanOrEqual(viewport.height + 2)
}

async function assertViewportLayoutAndStickyActions(page: Page, routeLabel: string, vpLabel: string): Promise<void> {
  const report = await page.evaluate(() => {
    const isOpaqueColor = (colorStr: string): boolean => {
      const normalized = colorStr.trim().toLowerCase()
      if (!normalized || normalized === 'transparent') return false
      const rgbaMatch = /^rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*([\d.]+)\s*\)$/.exec(normalized)
      if (rgbaMatch) return Number.parseFloat(rgbaMatch[1]) >= 0.99
      const slashMatch = /\/\s*([\d.]+)(%?)\s*\)$/.exec(normalized)
      if (slashMatch) {
        const raw = Number.parseFloat(slashMatch[1])
        return (slashMatch[2] === '%' ? raw / 100 : raw) >= 0.99
      }
      return true
    }

    const overflowX = document.documentElement.scrollWidth - window.innerWidth
    const overflowCulprits: string[] = []
    if (overflowX > 2) {
      for (const el of Array.from(document.querySelectorAll('*'))) {
        const rect = el.getBoundingClientRect()
        if (rect.width === 0 || rect.height === 0) continue
        if (rect.right > window.innerWidth + 2) {
          const style = window.getComputedStyle(el)
          // Skip elements clipped by a scrollable/hidden ancestor
          let parent = el.parentElement
          let clipped = false
          while (parent && parent !== document.documentElement) {
            const pStyle = window.getComputedStyle(parent)
            if (pStyle.overflowX === 'auto' || pStyle.overflowX === 'scroll' || pStyle.overflowX === 'hidden') {
              clipped = true
              break
            }
            parent = parent.parentElement
          }
          if (!clipped && overflowCulprits.length < 8) {
            const cls = typeof el.className === 'string' ? el.className.slice(0, 60) : ''
            overflowCulprits.push(
              `${el.tagName.toLowerCase()}.${cls}[right=${String(Math.round(rect.right))}/${String(window.innerWidth)},pos=${style.position}]`,
            )
          }
        }
      }
    }
    const violations: string[] = []

    const tables = Array.from(document.querySelectorAll('table'))
    for (const [tIdx, tableEl] of tables.entries()) {
      const style = window.getComputedStyle(tableEl)
      if (style.display === 'none' || style.visibility === 'hidden') continue
      const rect = tableEl.getBoundingClientRect()
      if (rect.width === 0 || rect.height === 0) continue

      const headerRow = tableEl.querySelector('thead tr')
      if (!headerRow) continue
      const headers = Array.from(headerRow.children).filter(
        (el): el is HTMLTableCellElement => el.tagName === 'TH' || el.tagName === 'TD',
      )
      const actionIdx = headers.findIndex((c) => c.textContent.trim() === '操作')
      if (actionIdx === -1) continue

      const actionTh = headers[actionIdx]
      const thStyle = window.getComputedStyle(actionTh)
      if (thStyle.position !== 'sticky') {
        violations.push(`table#${String(tIdx)} 操作列表头未 sticky 固定 (position=${thStyle.position})`)
      }
      if (!isOpaqueColor(thStyle.backgroundColor)) {
        violations.push(`table#${String(tIdx)} 操作列表头背景非不透明 (${thStyle.backgroundColor})`)
      }

      const bodyRows = Array.from(tableEl.querySelectorAll('tbody tr')).filter((tr) => {
        const cells = Array.from(tr.children)
        return cells.length > actionIdx && !(cells.length === 1 && cells[0]?.getAttribute('colspan'))
      })
      for (const [rIdx, tr] of bodyRows.slice(0, 6).entries()) {
        const actionTd = tr.children[actionIdx] as HTMLTableCellElement | undefined
        if (!actionTd) continue
        const tdStyle = window.getComputedStyle(actionTd)
        if (tdStyle.position !== 'sticky') {
          violations.push(`table#${String(tIdx)} row#${String(rIdx)} 操作列单元格未 sticky 固定`)
        }
        if (!isOpaqueColor(tdStyle.backgroundColor)) {
          violations.push(`table#${String(tIdx)} row#${String(rIdx)} 操作列单元格背景非不透明`)
        }
        const buttons = Array.from(actionTd.querySelectorAll('button, a')).filter((btn) => {
          const bRect = btn.getBoundingClientRect()
          return bRect.width > 0 && bRect.height > 0
        })
        for (const btn of buttons) {
          const bRect = btn.getBoundingClientRect()
          if (bRect.height > 44) {
            violations.push(
              `table#${String(tIdx)} row#${String(rIdx)} 操作按钮「${btn.textContent.trim()}」折行过高: ${String(Math.round(bRect.height))}px`,
            )
          }
        }
      }
    }

    return { overflowX, overflowCulprits, violations }
  })

  expect(
    report.overflowX,
    `${routeLabel} [${vpLabel}]: 文档不应横向溢出 (culprits=${JSON.stringify(report.overflowCulprits)})`,
  ).toBeLessThanOrEqual(2)
  expect(report.violations, `${routeLabel} [${vpLabel}]: 表格右侧固定操作列与单行按钮核验`).toEqual([])
}

test.describe.serial('v2 月度考核全链路、部门范围隔离与多视口亮暗主题验收 (#219)', () => {
  let seed: OrgAuthGoldenSeedResult
  let bizDb: ExternalBizDbInfo | null = null
  let adminTenantToken = ''
  let sales1DeptId = ''
  let sales2DeptId = ''
  let transferEmployeeId = ''
  const dataSourceName = 'E2E 销售只读数仓'
  let createdSchemeId = ''
  let createdVersionId = ''
  let mgrS1Username = ''
  let mgrS2Username = ''

  test.beforeAll(async ({ fullstack }) => {
    test.setTimeout(150_000)
    bizDb = createExternalBizDatabase(RUN_TAG)
    seed = await fullstack.seedOrgAuthGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })

    // 1. 创建第二名平台管理员 B，用于跨层级批准给 wang_fang 授予租户管理员（满足双人审批独立性）
    const platBUsername = `plat_v2_${RUN_TAG}`
    const platB = await fullstack.createPlatformAdmin({
      username: platBUsername,
      displayName: '平台复核员乙',
      email: `${platBUsername}@example.com`,
    })

    const adminApi = await playwrightRequest.newContext()
    const platBApi = await playwrightRequest.newContext()
    try {
      // 2. admin、platB、wang_fang 各自在独立上下文完成首次改密（避免共享 Cookie 触发单会话覆盖）
      const adminPending = await apiChangeInitialPassword(fullstack.backendURL, {
        login: seed.adminUsername,
        initialPassword: requireValue(seed.initialPasswords[seed.adminUsername], 'admin initial password'),
        newPassword: PASSWORDS.admin,
      })
      const platBPending = await apiChangeInitialPassword(fullstack.backendURL, {
        login: platBUsername,
        initialPassword: platB.initialPassword,
        newPassword: PASSWORDS.platB,
      })
      await apiChangeInitialPassword(fullstack.backendURL, {
        login: 'wang_fang',
        initialPassword: requireValue(seed.initialPasswords.wang_fang, 'wang_fang initial password'),
        newPassword: PASSWORDS.wangFang,
      })

      // 3. 在平台端配置 dev_local 指向 mockAiProviderURL，并配置全部 6 个 AI 场景默认路由（含 assessment_extract）
      const adminPlatformToken = await apiEnterPlatform(adminApi, fullstack.backendURL, adminPending)
      const mockUrl = requireValue(fullstack.mockAiProviderURL, 'mockAiProviderURL')

      const provListRes = await adminApi.get(`${fullstack.backendURL}/api/v1/platform/ai/providers`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}` },
      })
      expect(provListRes.status()).toBe(200)
      const provListJson = (await provListRes.json()) as {
        items: Array<{
          provider_code: string
          version: number
          models: Array<{ model_id: string; model_name: string }>
        }>
      }
      const devProv = requireValue(
        provListJson.items.find((p) => p.provider_code === 'dev_local'),
        'dev_local provider',
      )

      const putDevRes = await adminApi.put(`${fullstack.backendURL}/api/v1/platform/ai/providers/dev_local`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}` },
        data: {
          enabled: true,
          dev_base_url: `${mockUrl}/v1`,
          api_key: MOCK_DUMMY_API_KEY,
          expected_version: devProv.version,
        },
      })
      expect(putDevRes.status()).toBe(200)

      const modelPrimaryRes = await adminApi.post(
        `${fullstack.backendURL}/api/v1/platform/ai/providers/dev_local/models`,
        {
          headers: { Authorization: `Bearer ${adminPlatformToken}` },
          data: {
            model_name: 'mock-chat',
            display_name: '本地模拟主用模型',
            input_price_per_million: 0,
            output_price_per_million: 0,
            enabled: true,
          },
        },
      )
      expect(modelPrimaryRes.status()).toBe(201)
      const primaryModelId = ((await modelPrimaryRes.json()) as { model_id: string }).model_id

      const modelBackupRes = await adminApi.post(
        `${fullstack.backendURL}/api/v1/platform/ai/providers/dev_local/models`,
        {
          headers: { Authorization: `Bearer ${adminPlatformToken}` },
          data: {
            model_name: 'mock-backup',
            display_name: '本地模拟备用模型',
            input_price_per_million: 0,
            output_price_per_million: 0,
            enabled: true,
          },
        },
      )
      expect(modelBackupRes.status()).toBe(201)
      const backupModelId = ((await modelBackupRes.json()) as { model_id: string }).model_id

      const routesRes = await adminApi.get(`${fullstack.backendURL}/api/v1/platform/ai/scene-routes`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}` },
      })
      expect(routesRes.status()).toBe(200)
      const routesJson = (await routesRes.json()) as {
        items: Array<{ scene: string; version: number; prompt_version: string }>
      }
      for (const routeItem of routesJson.items) {
        const putRoute = await adminApi.put(
          `${fullstack.backendURL}/api/v1/platform/ai/scene-routes/${routeItem.scene}`,
          {
            headers: { Authorization: `Bearer ${adminPlatformToken}` },
            data: {
              primary_model_id: primaryModelId,
              backup_model_id: backupModelId,
              prompt_version: routeItem.prompt_version,
              expected_version: routeItem.version,
            },
          },
        )
        expect(putRoute.status(), `配置场景路由失败: ${routeItem.scene}`).toBe(200)
      }

      // 调高 basic 套餐 RPM 配额避免 E2E 连续请求触发默认 10 RPM 限流
      const plansRes = await adminApi.get(`${fullstack.backendURL}/api/v1/platform/plans`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}` },
      })
      const plansJson = (await plansRes.json()) as { items: Array<{ plan_id: string }> }
      const basicPlanId = requireValue(plansJson.items[0]?.plan_id, 'basicPlanId')
      const planDetailRes = await adminApi.get(`${fullstack.backendURL}/api/v1/platform/plans/${basicPlanId}`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}` },
      })
      const planDetail = (await planDetailRes.json()) as {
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
      const raiseRpm = await adminApi.put(`${fullstack.backendURL}/api/v1/platform/plans/${basicPlanId}`, {
        headers: { Authorization: `Bearer ${adminPlatformToken}` },
        data: {
          name: planDetail.name,
          permission_codes: planDetail.permission_codes,
          quotas: { ...planDetail.quotas, ai_requests_per_user_per_minute: 120 },
          version: planDetail.version,
        },
      })
      expect(raiseRpm.status()).toBe(200)

      // 4. 进入租户 alpha：查询部门树，创建业务数据源、调岗员工 V2_E2E_TR、并为 wang_fang 授予第二名租户管理员
      adminTenantToken = await apiEnterTenant(adminApi, fullstack.backendURL, adminPlatformToken, seed.alphaTenantId)
      const deptTreeRes = await adminApi.get(`${fullstack.backendURL}/api/v1/tenant/org/departments`, {
        headers: { Authorization: `Bearer ${adminTenantToken}` },
      })
      expect(deptTreeRes.status()).toBe(200)
      interface DeptNode {
        department_id: string
        name: string
        children?: DeptNode[]
      }
      const rootNode = ((await deptTreeRes.json()) as { root: DeptNode }).root
      const findDept = (node: DeptNode, targetName: string): string | null => {
        if (node.name === targetName) return node.department_id
        for (const ch of node.children ?? []) {
          const hit = findDept(ch, targetName)
          if (hit) return hit
        }
        return null
      }
      sales1DeptId = requireValue(findDept(rootNode, '销售一部'), '销售一部 department_id')
      sales2DeptId = requireValue(findDept(rootNode, '销售二部'), '销售二部 department_id')

      // 注册外部只读业务数据源
      const dsRes = await adminApi.post(`${fullstack.backendURL}/api/v1/tenant/data-sources`, {
        headers: { Authorization: `Bearer ${adminTenantToken}` },
        data: {
          code: 'e2e_sales_dw',
          name: dataSourceName,
          description: 'E2E 考核双月销售只读业务库',
          db_kind: 'postgresql',
          host: bizDb.host,
          port: bizDb.port,
          database_name: bizDb.databaseName,
          schema_name: 'public',
          username: bizDb.username,
          password: bizDb.password,
          ssl_mode: 'disable',
          allowed_tables: ['monthly_sales_metrics'],
        },
      })
      expect(dsRes.status()).toBe(201)

      // 创建跨月调岗员工 V2_E2E_TR（初始在销售一部）
      const trEmpRes = await adminApi.post(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${adminTenantToken}` },
        data: {
          account: {
            mode: 'new',
            username: `v2_tr_${RUN_TAG}`,
            display_name: TRANSFER_EMP_NAME,
            email: `v2_tr_${RUN_TAG}@example.com`,
          },
          employee_no: TRANSFER_EMP_NO,
          display_name: TRANSFER_EMP_NAME,
          primary_department_id: sales1DeptId,
        },
      })
      expect(trEmpRes.status()).toBe(201)
      transferEmployeeId = ((await trEmpRes.json()) as { employee_id: string }).employee_id

      // 查出 wang_fang 的 employee_id，为其发起授予租户管理员审批单并由平台管理员 B 跨层级批准
      const empSearchRes = await adminApi.get(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
        headers: { Authorization: `Bearer ${adminTenantToken}` },
        params: { keyword: 'SUBJ_WF' },
      })
      const wfEmp = (
        (await empSearchRes.json()) as { items: Array<{ employee_id: string; employee_no: string }> }
      ).items.find((e) => e.employee_no === 'SUBJ_WF')
      const wfEmployeeId = requireValue(wfEmp?.employee_id, 'SUBJ_WF employee_id')

      const grantReqRes = await adminApi.post(`${fullstack.backendURL}/api/v1/tenant/approvals`, {
        headers: { Authorization: `Bearer ${adminTenantToken}` },
        data: {
          action: 'grant_tenant_admin',
          employee_id: wfEmployeeId,
          reason: 'E2E 补位第二名租户管理员以验证双人考核公式发布审批',
        },
      })
      expect(grantReqRes.status()).toBe(201)
      const grantApproval = (await grantReqRes.json()) as { approval_id: string; version: number }

      const platBToken = await apiEnterPlatform(platBApi, fullstack.backendURL, platBPending)
      const approveGrantRes = await platBApi.post(
        `${fullstack.backendURL}/api/v1/platform/approvals/${grantApproval.approval_id}/approve`,
        {
          headers: { Authorization: `Bearer ${platBToken}` },
          data: { version: grantApproval.version, comment: '跨层级复核通过' },
        },
      )
      expect(approveGrantRes.status()).toBe(200)

      // 5. 创建考核部门经理角色（DEPARTMENT_AND_BELOW）及销售一部/销售二部两位独立范围经理账号
      const mgrRoleRes = await adminApi.post(`${fullstack.backendURL}/api/v1/tenant/roles`, {
        headers: { Authorization: `Bearer ${adminTenantToken}` },
        data: {
          code: 'e2e_assess_mgr',
          name: 'E2E 考核部门经理',
          permission_codes: [
            'assessment:scheme:read',
            'assessment:result:read',
            'assessment:result:export',
            'assessment:dashboard:read',
            'ai:assistant:use',
          ],
          data_scope: { type: 'department_and_below' },
          field_policies: [{ field_key: 'user.employee.phone', level: 'mask' }],
        },
      })
      expect(mgrRoleRes.status()).toBe(201)
      const mgrRoleId = ((await mgrRoleRes.json()) as { role_id: string }).role_id

      mgrS1Username = `e2e_mgr_s1_${RUN_TAG}`
      mgrS2Username = `e2e_mgr_s2_${RUN_TAG}`
      for (const spec of [
        {
          username: mgrS1Username,
          empNo: 'E2E_MGR_S1',
          name: '林一部经理',
          deptId: sales1DeptId,
          newPwd: PASSWORDS.mgrS1,
        },
        {
          username: mgrS2Username,
          empNo: 'E2E_MGR_S2',
          name: '沈二部经理',
          deptId: sales2DeptId,
          newPwd: PASSWORDS.mgrS2,
        },
      ]) {
        const createEmp = await adminApi.post(`${fullstack.backendURL}/api/v1/tenant/users/employees`, {
          headers: { Authorization: `Bearer ${adminTenantToken}` },
          data: {
            account: {
              mode: 'new',
              username: spec.username,
              display_name: spec.name,
              email: `${spec.username}@example.com`,
            },
            employee_no: spec.empNo,
            display_name: spec.name,
            primary_department_id: spec.deptId,
          },
        })
        expect(createEmp.status()).toBe(201)
        const empJson = (await createEmp.json()) as { employee_id: string; initial_password: string }
        const assignRes = await adminApi.post(`${fullstack.backendURL}/api/v1/tenant/roles/assignments`, {
          headers: { Authorization: `Bearer ${adminTenantToken}` },
          data: {
            employee_id: empJson.employee_id,
            role_id: mgrRoleId,
            department_id: spec.deptId,
          },
        })
        expect(assignRes.status()).toBe(201)
        await apiChangeInitialPassword(fullstack.backendURL, {
          login: spec.username,
          initialPassword: empJson.initial_password,
          newPassword: spec.newPwd,
        })
      }
    } finally {
      await adminApi.dispose()
      await platBApi.dispose()
    }
  })

  test.afterAll(() => {
    dropExternalBizDatabase(bizDb)
  })

  test('01. v2 全链路：建方案 → 上传文档 → AI 提取 → 原文对照确认 → 标准答案试算 → 双人审批发布 → 取数配置与预览 → 双月计算 → 结果下钻与 AI 摘要 → 正式导出 → 看板 → AI 筛选', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(240_000)

    // === 第一段：作者 wang_fang 完成 建方案 -> 上传 -> AI 提取 -> 逐条确认 -> 标准答案试算 -> 提交发布审批 ===
    const authorCtx = await openFreshContext(browser, fullstack.baseURL)
    const authorPage = await authorCtx.newPage()

    try {
      await uiLoginAndEnterTenant(authorPage, {
        username: 'wang_fang',
        password: PASSWORDS.wangFang,
        tenantCode: TENANT_ALPHA_CODE,
      })
      const authorErrors = trackBrowserErrors(authorPage)

      // 1. 导航至“考核方案”并新建方案
      await clickSidebarMenuLink(authorPage, '租户工作区导航', '考核与分析', '考核方案')
      await expect(authorPage).toHaveURL(/\/assessment\/schemes/, { timeout: 15_000 })
      await authorPage.getByRole('button', { name: '新建方案' }).click()

      const schemeModal = authorPage.getByRole('dialog')
      await expect(schemeModal).toBeVisible()
      await schemeModal.locator('#assessment-scheme-code-input').fill(SCHEME_CODE)
      await schemeModal.locator('#assessment-scheme-name-input').fill(SCHEME_NAME)
      await selectProOptionByText(
        authorPage,
        schemeModal.getByRole('button', { name: '选择归属部门' }),
        '黄金验收租户甲',
      )
      await selectProOptionByText(
        authorPage,
        schemeModal.getByRole('button', { name: '选择默认数据源' }),
        dataSourceName,
      )
      await schemeModal
        .locator('#assessment-scheme-description-input')
        .fill('覆盖双月销售业绩与回款占比综合考核全链路验收')
      await schemeModal.getByRole('button', { name: '创建方案' }).click()

      await expect(authorPage.getByText(`已新建考核方案「${SCHEME_NAME}」`)).toBeVisible({ timeout: 15_000 })
      const schemeRow = authorPage.locator('tbody tr', { hasText: SCHEME_NAME })
      await expect(schemeRow).toBeVisible()
      await schemeRow.getByRole('button', { name: '详情' }).click()
      await expect(authorPage).toHaveURL(/\/assessment\/schemes\/[0-9a-f-]+/, { timeout: 15_000 })
      createdSchemeId = requireValue(/\/assessment\/schemes\/([0-9a-f-]+)/.exec(authorPage.url())?.[1], 'schemeId')

      // 2. 新建月度公式版本（2026-10）并进入公式工作台
      await authorPage.getByRole('button', { name: '新建公式版本' }).click()
      const versionModal = authorPage.getByRole('dialog')
      await expect(versionModal).toBeVisible()
      await selectProMonth(authorPage, versionModal.getByRole('button', { name: '公式生效月份' }), MONTH_1)
      await versionModal.getByRole('button', { name: '创建并进入工作台' }).click()

      await expect(authorPage).toHaveURL(/\/assessment\/schemes\/[0-9a-f-]+\/versions\/[0-9a-f-]+/, {
        timeout: 15_000,
      })
      createdVersionId = requireValue(/\/versions\/([0-9a-f-]+)/.exec(authorPage.url())?.[1], 'versionId')

      // 3. 上传考核方案文档并触发 AI 提取（模拟供应商），观察实时提取完成
      const extractPanel = authorPage.getByTestId('formula-extract-panel')
      await expect(extractPanel).toBeVisible()
      const planDocText = [
        '# 2026 年 10 月销售月度绩效考核方案',
        '一、销售业绩达成率（权重 60%）：按实际销售额/目标销售额分段线性计分，最高 120 分。',
        '二、回款占比得分（权重 40%）：按回款金额/开票金额阶梯计分，95% 以上得 100 分。',
      ].join('\n')

      await extractPanel.locator('input[type="file"]').setInputFiles({
        name: '2026-10-sales-assessment-plan.txt',
        mimeType: 'text/plain',
        buffer: Buffer.from(planDocText, 'utf8'),
      })
      await extractPanel.getByRole('button', { name: '开始上传' }).click()
      await expect(extractPanel.getByTestId('multipart-complete-summary')).toBeVisible({ timeout: 20_000 })

      await extractPanel.getByRole('button', { name: '触发 AI 提取' }).click()
      await expect(authorPage.getByTestId('formula-metric-workbench')).toBeVisible({ timeout: 30_000 })

      // 4. 对照左侧原文摘录逐条确认全部 2 项指标
      const salesCard = authorPage.getByTestId('source-excerpt-card-sales_achievement')
      const collCard = authorPage.getByTestId('source-excerpt-card-collection_ratio')
      await expect(salesCard).toBeVisible()
      await expect(salesCard).toContainText('销售业绩达成率')
      await expect(collCard).toBeVisible()
      await expect(collCard).toContainText('回款占比得分')

      // 精确匹配指标工作台中当前指标的“已逐条确认”状态：全部确认后的成功提示也含这几个字，子串匹配会同时命中两处（#246）
      const confirmedStatus = authorPage
        .getByTestId('formula-metric-workbench')
        .getByText('已逐条确认', { exact: true })

      await salesCard.click()
      await authorPage.getByRole('button', { name: '确认此指标' }).click()
      await expect(confirmedStatus).toBeVisible({ timeout: 10_000 })

      await collCard.click()
      await authorPage.getByRole('button', { name: '确认此指标' }).click()
      await expect(confirmedStatus).toBeVisible({ timeout: 10_000 })

      // 5. 切换至“标准答案试算”页签 -> 批量粘贴样本 -> 执行标准答案试算 -> 通过
      await authorPage.getByRole('tab', { name: /标准答案试算/ }).click()
      const trialPanel = authorPage.getByTestId('formula-trial-run-panel')
      await expect(trialPanel).toBeVisible()
      await trialPanel.getByRole('button', { name: '批量粘贴导入' }).click()
      const tsvSample = [
        'employee_no\tdepartment_code\tsales_actual\tsales_target\tcollection_amount\tinvoice_amount\texpected_total_score',
        'R1\tsales_1\t100\t100\t96\t100\t100',
        'SUBJ_ZM\tsales_1\t80\t100\t80\t100\t64',
      ].join('\n')
      await trialPanel.getByLabel('粘贴样本与期望结果数据').fill(tsvSample)
      await trialPanel.getByRole('button', { name: '解析并载入表格' }).click()
      await trialPanel.getByRole('button', { name: '执行标准答案试算' }).click()

      await expect(trialPanel.getByTestId('trial-overall-status')).toContainText('试算通过', { timeout: 20_000 })
      await expect(trialPanel.getByTestId('trial-comparison-table')).toBeVisible()

      // 6. 发起发布审批（弹窗居中校验）
      await trialPanel.getByRole('button', { name: '发起发布审批' }).click()
      const publishModal = authorPage.getByRole('dialog')
      await assertModalCenteredWithinViewport(authorPage, publishModal, '发起发布审批弹窗')
      await publishModal.getByLabel('申请发布原因').fill('E2E 全链路双指标已对照原文逐条确认并通过标准答案试算')
      await publishModal.getByRole('button', { name: '提交发布审批' }).click()
      await expect(authorPage.getByTestId('formula-approval-status-card')).toBeVisible({ timeout: 15_000 })
      await expect(authorPage.locator('body')).toContainText('审批中')

      expect(authorErrors.pageErrors, '作者流程不应出现未捕获 JS 异常').toEqual([])
      expect(authorErrors.consoleErrors, '作者流程不应出现控制台 error').toEqual([])
    } finally {
      await authorCtx.close()
    }

    // === 第二段：第二审批人 admin 批准发布 -> 配置取数与预览 -> 双月计算 -> 查询下钻与摘要 -> 导出 -> 看板 -> AI 筛选 ===
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    const adminPage = await adminCtx.newPage()

    try {
      await uiLoginAndEnterTenant(adminPage, {
        username: seed.adminUsername,
        password: PASSWORDS.admin,
        tenantCode: TENANT_ALPHA_CODE,
      })
      const adminErrors = trackBrowserErrors(adminPage)

      // 7. 审批中心双人复核批准发布公式
      await adminPage.goto('/system/approvals?tab=to_review')
      await dismissImportantReminderIfPresent(adminPage)
      await expect(adminPage.getByRole('heading', { name: '租户高危审批中心' })).toBeVisible({ timeout: 15_000 })
      const approvalRow = adminPage.getByRole('row').filter({ hasText: SCHEME_NAME }).first()
      await expect(approvalRow).toBeVisible({ timeout: 15_000 })
      await approvalRow.getByRole('button', { name: '去审批' }).click()

      const approvalDialog = adminPage.getByRole('dialog')
      await expect(approvalDialog).toBeVisible()
      await approvalDialog.getByRole('button', { name: '批准并执行' }).click()
      const confirmApprove = adminPage.getByRole('alertdialog')
      await expect(confirmApprove).toBeVisible()
      await confirmApprove.getByRole('button', { name: '确认批准' }).click()
      await expect(adminPage.locator('body')).toContainText('已批准高危审批单并完成执行', { timeout: 15_000 })

      // 核验公式版本状态已变为“已发布”
      await adminPage.goto(`/assessment/schemes/${createdSchemeId}/versions/${createdVersionId}`)
      await expect(adminPage.locator('body')).toContainText('已发布', { timeout: 15_000 })

      // 8. 配置方案只读取数 SQL 并执行取数预览
      await adminPage.goto(`/assessment/schemes/${createdSchemeId}`)
      await adminPage.getByRole('tab', { name: '取数配置' }).click()
      const fetchSql = [
        'SELECT employee_no, department_code, sales_actual, sales_target, collection_amount, invoice_amount',
        'FROM monthly_sales_metrics',
        'WHERE assessment_month = $effective_month',
        'ORDER BY employee_no',
      ].join('\n')
      await adminPage.locator('#scheme-fetch-sql').fill(fetchSql)
      await adminPage.getByRole('button', { name: '保存取数配置' }).click()
      await expect(adminPage.getByText(new RegExp(`已保存考核方案「${SCHEME_NAME}」取数配置`))).toBeVisible({
        timeout: 15_000,
      })

      await adminPage.getByRole('button', { name: '预览取数' }).click()
      const previewModal = adminPage.getByRole('dialog')
      await assertModalCenteredWithinViewport(adminPage, previewModal, '取数预览弹窗')
      await selectProMonth(adminPage, previewModal.getByTestId('fetch-preview-month-picker'), MONTH_1)
      await previewModal.getByRole('button', { name: '执行预览' }).click()
      await expect(previewModal).toContainText('R1', { timeout: 15_000 })
      await expect(previewModal).toContainText(TRANSFER_EMP_NO)
      await previewModal.getByRole('button', { name: '关闭' }).click()

      // 9. 发起第 1 月（2026-10）正式计算并等待批次完成
      await clickSidebarMenuLink(adminPage, '租户工作区导航', '考核与分析', '计算批次')
      await expect(adminPage).toHaveURL(/\/assessment\/runs/, { timeout: 15_000 })

      const launchMonthAndWait = async (targetMonth: string) => {
        await adminPage.getByRole('button', { name: '发起计算' }).click()
        const launchModal = adminPage.getByRole('dialog')
        await assertModalCenteredWithinViewport(adminPage, launchModal, `发起计算弹窗 (${targetMonth})`)
        await selectProOptionByText(adminPage, launchModal.getByRole('button', { name: '选择考核方案' }), SCHEME_NAME)
        await selectProMonth(adminPage, launchModal.getByRole('button', { name: '选择计算考核月份' }), targetMonth)
        await launchModal.getByRole('button', { name: '发起计算' }).click()
        await expect(launchModal).toBeHidden({ timeout: 15_000 })

        const batchRow = adminPage.locator('tbody tr', { hasText: targetMonth }).first()
        await expect(batchRow).toBeVisible({ timeout: 15_000 })
        await expect(batchRow).toContainText('已完成', { timeout: 45_000 })
      }

      await launchMonthAndWait(MONTH_1)

      // 在两月之间将 V2_E2E_TR（韩调岗）从销售一部调岗至销售二部（真实调岗服务接口）
      const transferRes = await adminPage.request.post(
        `${fullstack.backendURL}/api/v1/tenant/users/employees/${transferEmployeeId}/transfer`,
        {
          headers: { Authorization: `Bearer ${adminTenantToken}` },
          data: {
            to_department_id: sales2DeptId,
            revoke_old_roles: false,
            version: 1,
          },
        },
      )
      expect(transferRes.status()).toBe(200)

      // 发起第 2 月（2026-11）正式计算并等待批次完成
      await launchMonthAndWait(MONTH_2)

      // 10. 考核结果页：筛选 2026-11 查看双月迷你趋势 Sparkline + 得分下钻居中弹窗 + AI 单条受限摘要 + 零 PII 外发断言
      await clickSidebarMenuLink(adminPage, '租户工作区导航', '考核与分析', '考核结果')
      await expect(adminPage).toHaveURL(/\/assessment\/results/, { timeout: 15_000 })
      await waitForPageSettled(adminPage)

      await selectProMonth(adminPage, adminPage.getByRole('button', { name: '筛选考核月份' }), MONTH_2)
      await adminPage.getByRole('button', { name: '查询' }).click()
      await waitForPageSettled(adminPage)

      const r1Row = adminPage.locator('tbody tr', { hasText: 'R1' }).filter({ hasText: MONTH_2 }).first()
      await expect(r1Row).toBeVisible({ timeout: 15_000 })
      await expect(r1Row).toContainText('109.00')
      await expect(r1Row.locator('[data-testid^="result-trend-sparkline-"]')).toBeVisible()

      await r1Row.getByRole('button', { name: '得分下钻' }).click()
      const drillModal = adminPage.getByRole('dialog').last()
      await assertModalCenteredWithinViewport(adminPage, drillModal, '得分下钻居中弹窗')
      await expect(drillModal).toContainText('销售业绩达成率', { timeout: 15_000 })
      await expect(drillModal).toContainText('回款占比得分')

      // 在得分下钻弹窗内触发单条 AI 摘要（<AiSummary>）
      await drillModal.getByTestId('ai-summary-trigger-assessments.result').click()
      const summaryDialog = adminPage.getByTestId('ai-summary-dialog-assessments.result')
      await expect(summaryDialog).toBeVisible({ timeout: 15_000 })
      await expect(summaryDialog.getByTestId('ai-summary-content-assessments.result')).toContainText('员工 #1', {
        timeout: 15_000,
      })
      await expect(summaryDialog.getByTestId('ai-summary-content-assessments.result')).toContainText('销售一部')
      await summaryDialog.getByRole('button', { name: '关闭' }).click()
      await expect(summaryDialog).toBeHidden({ timeout: 5_000 })
      await drillModal.getByRole('button', { name: '关闭' }).click()
      await expect(drillModal).toBeHidden({ timeout: 5_000 })

      // 核验外发给模拟 AI 供应商的 assessments.result 载荷绝不含工号、姓名与手机号明文
      const capturePath = requireValue(fullstack.mockAiCapturePath, 'mockAiCapturePath')
      const captureLines = readFileSync(capturePath, 'utf8')
        .split('\n')
        .filter((ln) => ln.includes('assessments.result'))
      expect(captureLines.length).toBeGreaterThanOrEqual(1)
      const latestResultCapture = captureLines[captureLines.length - 1]
      expect(latestResultCapture).toContain('员工 #1')
      expect(latestResultCapture).not.toContain('员工甲一')
      expect(latestResultCapture).not.toContain('13800138001')

      // 11. 正式导出（含水印 Excel 核验）
      await adminPage.getByRole('button', { name: '导出结果' }).click()
      const exportModal = adminPage.getByRole('dialog')
      await assertModalCenteredWithinViewport(adminPage, exportModal, '导出考核结果弹窗')
      const downloadPromise = adminPage.waitForEvent('download', { timeout: 30_000 })
      await exportModal.getByRole('button', { name: '确认导出' }).click()
      const download = await downloadPromise
      expect(download.suggestedFilename()).toMatch(/\.xlsx$/)
      const downloadedPath = await download.path()
      expect(downloadedPath).toBeTruthy()
      if (downloadedPath) {
        const xlsxInfo = await fullstack.inspectXlsxWatermark(downloadedPath)
        expect(xlsxInfo.rowCount).toBeGreaterThanOrEqual(6)
        expect(xlsxInfo.headerText + xlsxInfo.footerText).toBeTruthy()
      }
      await exportModal.getByRole('button', { name: '完成' }).click()
      await expect(exportModal).toBeHidden({ timeout: 5_000 })

      // 12. <AiFilter> 自然语言筛选：“2026-11 销售一部 80 分以下” -> 仅保留 2026-11 张明（SUBJ_ZM，70.00）
      await adminPage.getByTestId('ai-filter-trigger').click()
      const filterDialog = adminPage.getByTestId('ai-filter-dialog')
      await assertModalCenteredWithinViewport(adminPage, filterDialog, 'AI 自然语言筛选弹窗')
      await filterDialog.getByTestId('ai-filter-input').fill('2026-11 销售一部 80 分以下')
      await filterDialog.getByTestId('ai-filter-generate-btn').click()
      await expect(filterDialog.getByTestId('ai-filter-result')).toBeVisible({ timeout: 15_000 })
      await expect(filterDialog.getByTestId('ai-filter-result')).toContainText('销售一部')
      await filterDialog.getByTestId('ai-filter-apply-btn').click()
      await expect(filterDialog).toBeHidden({ timeout: 5_000 })
      // 与 UsersPage / DESIGN.md §6.2 一致：回填草稿条件后由用户核对点击「查询」执行
      await adminPage.getByRole('button', { name: '查询', exact: true }).click()

      await expect(adminPage.locator('tbody tr', { hasText: 'SUBJ_ZM' })).toHaveCount(1, { timeout: 15_000 })
      await expect(adminPage.locator('tbody tr', { hasText: 'SUBJ_ZM' })).toContainText('70.00')
      await expect(adminPage.locator('tbody tr', { hasText: 'R1' })).toHaveCount(0)
      await expect(adminPage.locator('tbody tr', { hasText: 'R2' })).toHaveCount(0)

      // 13. 考核看板：验证 5 张 KPI 指标卡与 3 个 ECharts 图表正常渲染且零报错
      await clickSidebarMenuLink(adminPage, '租户工作区导航', '考核与分析', '考核看板')
      await expect(adminPage).toHaveURL(/\/assessment\/dashboard/, { timeout: 15_000 })
      await waitForPageSettled(adminPage)

      for (const kpiId of [
        'kpi-participant-count',
        'kpi-avg-score',
        'kpi-median-score',
        'kpi-max-score',
        'kpi-min-score',
      ]) {
        await expect(adminPage.getByTestId(kpiId)).toBeVisible({ timeout: 15_000 })
      }
      await expect(adminPage.getByTestId('kpi-participant-count')).toContainText('6')

      for (const chartId of ['chart-score-distribution', 'chart-department-comparison', 'chart-monthly-trend']) {
        const chartEl = adminPage.getByTestId(chartId)
        await expect(chartEl).toBeVisible({ timeout: 15_000 })
        const canvas = chartEl.locator('canvas').first()
        await expect(canvas).toBeVisible({ timeout: 15_000 })
        const box = await canvas.boundingBox()
        expect(box && box.width > 100 && box.height > 100, `看板图表 ${chartId} 应渲染非零尺寸画布`).toBe(true)
      }

      expect(adminErrors.pageErrors, '管理员全链路不应出现未捕获 JS 异常').toEqual([])
      expect(adminErrors.consoleErrors, '管理员全链路不应出现控制台 error').toEqual([])
    } finally {
      await adminCtx.close()
    }
  })

  test('02. 部门范围不同的两个经理结果隔离（含跨月调岗固化主部门验收）', async ({ browser, fullstack }) => {
    test.setTimeout(120_000)

    // 经理一：销售一部范围（2026-10 见 R1/SUBJ_ZM/V2_E2E_TR；2026-11 仅见 R1/SUBJ_ZM，不见已调离的韩调岗）
    const s1Ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await s1Ctx.newPage()
      await uiLoginAndEnterTenant(page, {
        username: mgrS1Username,
        password: PASSWORDS.mgrS1,
        tenantCode: TENANT_ALPHA_CODE,
      })
      const errors = trackBrowserErrors(page)

      await page.goto(`/assessment/results?scheme_id=${createdSchemeId}&assessment_month=${MONTH_1}`)
      await waitForPageSettled(page)
      await expect(page.locator('tbody tr', { hasText: 'R1' })).toBeVisible({ timeout: 15_000 })
      await expect(page.locator('tbody tr', { hasText: 'SUBJ_ZM' })).toBeVisible()
      await expect(page.locator('tbody tr', { hasText: TRANSFER_EMP_NO })).toBeVisible()
      await expect(page.locator('tbody tr', { hasText: 'R2' })).toHaveCount(0)
      await expect(page.locator('tbody tr', { hasText: 'R3' })).toHaveCount(0)

      await page.goto(`/assessment/results?scheme_id=${createdSchemeId}&assessment_month=${MONTH_2}`)
      await waitForPageSettled(page)
      await expect(page.locator('tbody tr', { hasText: 'R1' })).toBeVisible({ timeout: 15_000 })
      await expect(page.locator('tbody tr', { hasText: 'SUBJ_ZM' })).toBeVisible()
      await expect(page.locator('tbody tr', { hasText: TRANSFER_EMP_NO })).toHaveCount(0)
      await expect(page.locator('tbody tr', { hasText: 'R2' })).toHaveCount(0)

      expect(errors.pageErrors).toEqual([])
      expect(errors.consoleErrors).toEqual([])
    } finally {
      await s1Ctx.close()
    }

    // 经理二：销售二部范围（2026-10 仅见 R2/SUBJ_ZL，不见调岗前的韩调岗；2026-11 见韩调岗/R2/SUBJ_ZL）
    const s2Ctx = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await s2Ctx.newPage()
      await uiLoginAndEnterTenant(page, {
        username: mgrS2Username,
        password: PASSWORDS.mgrS2,
        tenantCode: TENANT_ALPHA_CODE,
      })
      const errors = trackBrowserErrors(page)

      await page.goto(`/assessment/results?scheme_id=${createdSchemeId}&assessment_month=${MONTH_1}`)
      await waitForPageSettled(page)
      await expect(page.locator('tbody tr', { hasText: 'R2' })).toBeVisible({ timeout: 15_000 })
      await expect(page.locator('tbody tr', { hasText: 'SUBJ_ZL' })).toBeVisible()
      await expect(page.locator('tbody tr', { hasText: TRANSFER_EMP_NO })).toHaveCount(0)
      await expect(page.locator('tbody tr', { hasText: 'R1' })).toHaveCount(0)

      await page.goto(`/assessment/results?scheme_id=${createdSchemeId}&assessment_month=${MONTH_2}`)
      await waitForPageSettled(page)
      await expect(page.locator('tbody tr', { hasText: TRANSFER_EMP_NO })).toBeVisible({ timeout: 15_000 })
      await expect(page.locator('tbody tr', { hasText: 'R2' })).toBeVisible()
      await expect(page.locator('tbody tr', { hasText: 'SUBJ_ZL' })).toBeVisible()
      await expect(page.locator('tbody tr', { hasText: 'R1' })).toHaveCount(0)

      expect(errors.pageErrors).toEqual([])
      expect(errors.consoleErrors).toEqual([])
    } finally {
      await s2Ctx.close()
    }
  })

  test('03. 全部 6 个考核新页面多视口窄屏（1280×800 / 768×1024 / 375×812）与亮暗模式 /interface-review 核验', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(180_000)

    const ctx = await openFreshContext(browser, fullstack.baseURL)
    const page = await ctx.newPage()

    const routesToAudit: ReadonlyArray<{ path: string; label: string }> = [
      { path: '/assessment/schemes', label: '考核方案列表页' },
      { path: `/assessment/schemes/${createdSchemeId}`, label: '考核方案详情页' },
      { path: `/assessment/schemes/${createdSchemeId}/versions/${createdVersionId}`, label: '公式工作台页' },
      { path: '/assessment/runs', label: '计算批次页' },
      { path: '/assessment/results', label: '考核结果页' },
      { path: '/assessment/dashboard', label: '考核看板页' },
    ]

    const viewports: ReadonlyArray<{ label: string; width: number; height: number }> = [
      { label: 'desktop-1280x800', width: 1280, height: 800 },
      { label: 'tablet-768x1024', width: 768, height: 1024 },
      { label: 'mobile-375x812', width: 375, height: 812 },
    ]

    try {
      await uiLoginAndEnterTenant(page, {
        username: seed.adminUsername,
        password: PASSWORDS.admin,
        tenantCode: TENANT_ALPHA_CODE,
      })
      await dismissImportantReminderIfPresent(page)
      const errors = trackBrowserErrors(page)

      for (const theme of ['brand-light', 'brand-dark'] as const) {
        const currentTheme = await page.locator('html').getAttribute('data-theme')
        if (currentTheme !== theme) {
          const themeBtn = page.getByRole('button', {
            name: /切换至暗色模式|切换至浅色模式|切换至亮色模式|切换为暗色主题|切换为浅色主题/,
          })
          await themeBtn.click()
          await expect(page.locator('html')).toHaveAttribute('data-theme', theme)
        }

        for (const route of routesToAudit) {
          await page.goto(route.path)
          await waitForPageSettled(page)

          for (const vp of viewports) {
            await page.setViewportSize({ width: vp.width, height: vp.height })
            await page.waitForTimeout(160)
            await assertViewportLayoutAndStickyActions(page, route.label, `${theme}/${vp.label}`)
          }
        }
      }

      // 恢复浅色模式并逐视口核验核心考核弹窗严格居中且不裁剪底部
      const currentTheme = await page.locator('html').getAttribute('data-theme')
      if (currentTheme !== 'brand-light') {
        await page
          .getByRole('button', {
            name: /切换至暗色模式|切换至浅色模式|切换至亮色模式|切换为暗色主题|切换为浅色主题/,
          })
          .click()
        await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')
      }

      // 弹窗 1：新建考核方案弹窗
      await page.goto('/assessment/schemes')
      await waitForPageSettled(page)
      for (const vp of viewports) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await page.getByRole('button', { name: '新建方案' }).click()
        const dlg = page.getByRole('dialog')
        await assertModalCenteredWithinViewport(page, dlg, `新建考核方案弹窗 [${vp.label}]`)
        await dlg.getByRole('button', { name: '取消' }).click()
        await expect(dlg).toBeHidden({ timeout: 5_000 })
      }

      // 弹窗 2：发起月度考核计算弹窗
      await page.goto('/assessment/runs')
      await waitForPageSettled(page)
      for (const vp of viewports) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await page.getByRole('button', { name: '发起计算' }).click()
        const dlg = page.getByRole('dialog')
        await assertModalCenteredWithinViewport(page, dlg, `发起计算弹窗 [${vp.label}]`)
        await dlg.getByRole('button', { name: '取消' }).click()
        await expect(dlg).toBeHidden({ timeout: 5_000 })
      }

      // 弹窗 3：得分下钻弹窗
      await page.goto('/assessment/results')
      await waitForPageSettled(page)
      for (const vp of viewports) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        const firstDrillBtn = page.locator('tbody tr').first().getByRole('button', { name: '得分下钻' })
        await firstDrillBtn.click()
        const dlg = page.getByRole('dialog')
        await assertModalCenteredWithinViewport(page, dlg, `得分下钻弹窗 [${vp.label}]`)
        await dlg.getByRole('button', { name: '关闭' }).click()
        await expect(dlg).toBeHidden({ timeout: 5_000 })
      }

      expect(errors.pageErrors, '多视口与亮暗主题巡检不应出现未捕获 JS 异常').toEqual([])
      expect(errors.consoleErrors, '多视口与亮暗主题巡检不应出现控制台 error').toEqual([])
    } finally {
      await ctx.close()
    }
  })
})
