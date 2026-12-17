/**
 * Q4-01（#389）合成市场采价、地推采集、渠道销售三场景真实浏览器端到端验收（单 worker Chrome）。
 *
 * 全程基于真实 FastAPI + PostgreSQL 18 + Procrastinate Worker + 本地回环 mock_ai_provider.py（--capture）：
 * - 零真实外部模型外发、零触碰真实业务库、零密钥泄露；
 * - 场景一（市场采价）：浏览器显式保存多批文件数据集（含交换列序追加）、画布双分支计算 20 / 22.5、
 *   可复核 CSV 导出与源数据重算复核一致、多区域华东降价自主探索实时流式分支与暂停/撤销（正式画布零改动）、
 *   「门店覆盖率」缺失分母澄清（零模型调用）、浅色/深色主题与窄屏零溢出检查；
 * - 场景二（地推采集）：带前导零工号 001 的 Q56 经办匹配画布执行（保留 001、金额合计 60、未匹配行「乙」保留、
 *   当前主部门「销售一部」可见、零泄露销售二部隐藏员工）与自然语言带条件提案（零明文外发）；
 * - 场景三（渠道销售）：无部门外部只读 PG18 渠道销售表与目标表五级授权（仅华东、隐藏 secret_margin、脱敏手机号）、
 *   画布执行验证 600 与零华南/隐藏列/原手机号泄露、复杂跨源关联先出 Q18 待确认方案大纲（确认前零模型调用）再确认生成提案、
 *   汇总解读绑定可展开计算证据明细、模型访问记录弹窗审阅与全流程模拟网关外发报文零敏感泄露断言。
 */

import { spawnSync } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { existsSync, readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { expect, test as base, type Browser, type BrowserContext, type Page } from '@playwright/test'

import { startFullstackEnv, type FullstackEnv, type OrgAuthGoldenSeedResult } from './support/fullstack-harness'
import { clickSidebarMenuLink, selectProOptionByText, selectProOptionByValue } from './support/ui-helpers'

const E2E_DIR = dirname(fileURLToPath(import.meta.url))
const BACKEND_DIR = resolve(E2E_DIR, '..', '..', 'backend')
const RUN_TAG = randomBytes(3).toString('hex')
const TENANT_ALPHA_CODE = `e2e_q401_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_q401_b_${RUN_TAG}`
const MOCK_DUMMY_API_KEY = 'sk-e2e-q401-mock-key-987654'

const PASSWORDS = {
  admin: `AdmQ401!2026#${RUN_TAG}`,
  zhaoLei: `ZhaoQ401!2026#${RUN_TAG}`,
  liHua: `LiQ401!2026#${RUN_TAG}`,
  chenJing: `ChenQ401!2026#${RUN_TAG}`,
}

interface WorkerFixtures {
  fullstack: FullstackEnv
}

interface ExternalChannelDbInfo {
  host: string
  port: number
  databaseName: string
  username: string
  password: string
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_q401',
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

function requireValue<T>(value: T | null | undefined, label: string): T {
  if (value === null || value === undefined || value === '') {
    throw new Error(`缺少必需的 E2E 运行参数：${label}`)
  }
  return value
}

function readCaptureLines(capturePath: string): string[] {
  if (!existsSync(capturePath)) return []
  return readFileSync(capturePath, 'utf-8')
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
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
        // 忽略非 JSON 响应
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

async function loginFirstTime(
  page: Page,
  input: { username: string; initialPassword: string; newPassword: string },
): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible({ timeout: 15_000 })
  await page.getByPlaceholder('请输入用户名或邮箱').fill(input.username)
  await page.getByPlaceholder('请输入密码').fill(input.initialPassword)
  await page.getByRole('button', { name: '登录', exact: true }).click()

  await expect(page).toHaveURL(/\/change-password$/, { timeout: 15_000 })
  await page.getByPlaceholder('请输入当前密码').fill(input.initialPassword)
  await page.getByPlaceholder('请输入新密码').fill(input.newPassword)
  await page.getByPlaceholder('请再次输入新密码').fill(input.newPassword)
  await page.getByRole('button', { name: '确认修改密码', exact: true }).click()
}

async function loginWithPasswordAndEnterTenant(
  page: Page,
  input: { username: string; password: string; alphaCode: string; alphaName: string },
): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible({ timeout: 15_000 })
  await page.getByPlaceholder('请输入用户名或邮箱').fill(input.username)
  await page.getByPlaceholder('请输入密码').fill(input.password)
  await page.getByRole('button', { name: '登录', exact: true }).click()
  const tenantHeader = page.getByTestId('tenant-header-name')
  const alphaBtn = page.getByRole('button', { name: new RegExp(`${input.alphaCode}|${input.alphaName}`) })
  await expect(tenantHeader.or(alphaBtn)).toBeVisible({ timeout: 15_000 })
  if (await alphaBtn.isVisible()) {
    await alphaBtn.click()
  }
  await expect(tenantHeader).toBeVisible({ timeout: 15_000 })
}

async function enterAlphaAfterFirstLogin(
  page: Page,
  input: { username: string; initialPassword: string; newPassword: string; alphaCode: string; alphaName: string },
): Promise<void> {
  await loginFirstTime(page, input)
  const tenantHeader = page.getByTestId('tenant-header-name')
  const alphaBtn = page.getByRole('button', { name: new RegExp(`${input.alphaCode}|${input.alphaName}`) })
  await expect(tenantHeader.or(alphaBtn)).toBeVisible({ timeout: 15_000 })
  if (await alphaBtn.isVisible()) {
    await alphaBtn.click()
  }
  await expect(tenantHeader).toBeVisible({ timeout: 15_000 })
}

function createExternalChannelSalesDb(runTag: string): ExternalChannelDbInfo {
  const adminUrl = requireValue(process.env.TEST_POSTGRES_ADMIN_URL?.trim(), 'TEST_POSTGRES_ADMIN_URL')
  const dbName = `e2e_q401_sales_${runTag}`
  const roUser = `e2e_q401_ro_${runTag}`
  const roPass = `Q401Sales#${runTag}88`
  const pyCode = `
import json, sys
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

admin_url = make_url(sys.argv[1])
db_name, ro_user, ro_pass = sys.argv[2], sys.argv[3], sys.argv[4]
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
            CREATE TABLE channel_sales (
                dealer_code TEXT NOT NULL,
                region TEXT NOT NULL,
                dealer_phone TEXT NOT NULL,
                secret_margin NUMERIC(10, 2) NOT NULL,
                sales_amount NUMERIC(12, 2) NOT NULL
            )
        """))
        conn.execute(text("""
            INSERT INTO channel_sales VALUES
                ('DL01', '华东', '13800138001', 91.50, 200.00),
                ('DL02', '华东', '13800138002', 88.20, 400.00),
                ('DL03', '华南', '13900139003', 77.77, 9000.00)
        """))
        conn.execute(text("""
            CREATE TABLE channel_targets (
                dealer_code TEXT NOT NULL,
                target_amount NUMERIC(12, 2) NOT NULL
            )
        """))
        conn.execute(text("""
            INSERT INTO channel_targets VALUES
                ('DL01', 250.00),
                ('DL02', 500.00),
                ('DL03', 10000.00)
        """))
        conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{ro_user}"'))
        conn.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{ro_user}"'))
finally:
    biz_eng.dispose()

print(json.dumps({
    "host": admin_url.host or "127.0.0.1",
    "port": int(admin_url.port or 5432),
    "databaseName": dbName if False else db_name,
    "username": ro_user,
    "password": ro_pass,
}))
`
  const res = spawnSync('uv', ['run', '--no-sync', 'python', '-c', pyCode, adminUrl, dbName, roUser, roPass], {
    cwd: BACKEND_DIR,
    encoding: 'utf8',
    timeout: 30_000,
  })
  if (res.status !== 0) {
    throw new Error(`创建外部渠道销售只读测试库失败: ${res.stderr || res.stdout}`)
  }
  return JSON.parse(res.stdout.trim()) as ExternalChannelDbInfo
}

function dropExternalChannelSalesDb(info: ExternalChannelDbInfo | null): void {
  if (!info) return
  const adminUrl = process.env.TEST_POSTGRES_ADMIN_URL?.trim()
  if (!adminUrl) return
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
  spawnSync('uv', ['run', '--no-sync', 'python', '-c', pyCode, adminUrl, info.databaseName, info.username], {
    cwd: BACKEND_DIR,
    encoding: 'utf8',
    timeout: 20_000,
  })
}

function edge(source: string, target: string, extra: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: `e_${source}_${target}_${randomBytes(2).toString('hex')}`,
    source,
    source_port: 'output',
    target,
    target_port: 'main',
    ordinal: 0,
    ...extra,
  }
}

test.describe.serial('Q4-01（#389）市场采价、地推采集、渠道销售三场景真实浏览器端到端验收', () => {
  let seed: OrgAuthGoldenSeedResult
  let adminAlphaToken = ''
  let zhaoEmpId = ''
  let liEmpId = ''
  let chenEmpId = ''
  let sales1DeptId = ''
  let sales2DeptId = ''
  let externalDb: ExternalChannelDbInfo | null = null

  test.afterAll(() => {
    dropExternalChannelSalesDb(externalDb)
    externalDb = null
  })

  test('步骤 0：初始化平台本地模拟 AI 路由、租户档位授权与测试角色', async ({ browser, fullstack }) => {
    test.setTimeout(180_000)
    seed = await fullstack.seedOrgAuthGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })

    const ctx = await openFreshContext(browser, fullstack.baseURL)
    const page = await ctx.newPage()
    page.setDefaultTimeout(25_000)
    const tokenTracker = trackLatestAccessToken(page)

    try {
      await loginFirstTime(page, {
        username: seed.adminUsername,
        initialPassword: seed.initialPasswords[seed.adminUsername],
        newPassword: PASSWORDS.admin,
      })
      const { pageErrors, consoleErrors } = trackConsoleAndPageErrors(page)
      const platformSwitchBtn = page.getByRole('button', { name: /进入平台管理|平台管理/ })
      const aiNav = page.getByRole('navigation', { name: '平台管理导航' })
      await expect(platformSwitchBtn.or(aiNav)).toBeVisible({ timeout: 15_000 })
      if (await platformSwitchBtn.isVisible()) {
        await platformSwitchBtn.click()
      }
      await expect(aiNav).toBeVisible({ timeout: 15_000 })
      const platformToken = tokenTracker.getToken()
      expect(platformToken).toBeTruthy()

      // 在平台 AI 供应商配置界面启用 dev_local（指向回环 mock_ai_provider.py）并新增主备模型
      await clickSidebarMenuLink(page, '平台管理导航', '系统与 AI 配置', 'AI 供应商')
      await expect(page).toHaveURL(/\/platform\/ai-providers$/)
      const devCard = page.getByTestId('platform-ai-provider-card-dev_local')
      await expect(devCard).toBeVisible({ timeout: 15_000 })
      await devCard.getByText('已停用').click()
      await expect(devCard).toContainText('已启用')
      const mockUrl = requireValue(fullstack.mockAiProviderURL, 'mockAiProviderURL')
      await page.getByTestId('provider-dev-url-dev_local').fill(`${mockUrl}/v1`)
      await page.getByTestId('provider-key-input-dev_local').fill(MOCK_DUMMY_API_KEY)
      await page.getByTestId('provider-save-btn-dev_local').click()
      await expect(devCard).toContainText('已配置')

      for (const spec of [
        { name: 'mock-q401-primary', display: 'Q401模拟主用' },
        { name: 'mock-q401-backup', display: 'Q401模拟备用' },
      ]) {
        await page.getByTestId('platform-add-model-btn').click()
        await selectProOptionByValue(page, page.getByTestId('model-modal-provider'), 'dev_local')
        await page.getByTestId('model-modal-name').fill(spec.name)
        await page.getByTestId('model-modal-display-name').fill(spec.display)
        await page.getByTestId('model-modal-submit-btn').click()
        await expect(page.getByTestId('model-modal-submit-btn')).toBeHidden({ timeout: 15_000 })
      }

      await page.getByRole('tab', { name: '场景默认路由' }).click()
      const provResp = await page.request.get(`${fullstack.backendURL}/api/v1/platform/ai/providers`, {
        headers: { Authorization: `Bearer ${platformToken}` },
      })
      expect(provResp.status()).toBe(200)
      const provJson = (await provResp.json()) as {
        items: Array<{ provider_code: string; models: Array<{ model_id: string; model_name: string }> }>
      }
      const devModels = provJson.items.find((p) => p.provider_code === 'dev_local')?.models ?? []
      const primaryModelId = requireValue(
        devModels.find((m) => m.model_name === 'mock-q401-primary')?.model_id,
        'primaryModelId',
      )
      const backupModelId = requireValue(
        devModels.find((m) => m.model_name === 'mock-q401-backup')?.model_id,
        'backupModelId',
      )

      await selectProOptionByValue(page, page.getByTestId('platform-route-primary-analysis_chat'), primaryModelId)
      await selectProOptionByValue(page, page.getByTestId('platform-route-backup-analysis_chat'), backupModelId)
      await page.getByTestId('platform-route-save-analysis_chat').click()
      await expect(page.getByTestId('platform-scene-route-analysis_chat')).toContainText('已保存默认路由')

      // 提高 E2E 套餐每分钟 AI 请求配额避免连续测试触限
      const plansResp = await page.request.get(`${fullstack.backendURL}/api/v1/platform/plans`, {
        headers: { Authorization: `Bearer ${platformToken}` },
      })
      const plansJson = (await plansResp.json()) as { items: Array<{ plan_id: string }> }
      const basicPlanId = requireValue(plansJson.items[0]?.plan_id, 'basicPlanId')
      const detailResp = await page.request.get(`${fullstack.backendURL}/api/v1/platform/plans/${basicPlanId}`, {
        headers: { Authorization: `Bearer ${platformToken}` },
      })
      const planDetail = (await detailResp.json()) as {
        name: string
        version: number
        permission_codes: string[]
        quotas: Record<string, number>
      }
      const upPlanResp = await page.request.put(`${fullstack.backendURL}/api/v1/platform/plans/${basicPlanId}`, {
        headers: { Authorization: `Bearer ${platformToken}`, 'Content-Type': 'application/json' },
        data: {
          name: planDetail.name,
          permission_codes: planDetail.permission_codes,
          quotas: { ...planDetail.quotas, ai_requests_per_user_per_minute: 120 },
          version: planDetail.version,
        },
      })
      expect(upPlanResp.status()).toBe(200)

      // 切换进入 Alpha 租户配置模型档位与分析权限
      await page.getByTestId('workspace-switcher-trigger').click()
      await page.getByRole('button', { name: new RegExp(seed.alphaName) }).click()
      await expect(page.getByTestId('tenant-header-name')).toContainText(seed.alphaName, { timeout: 15_000 })
      adminAlphaToken = tokenTracker.getToken()
      expect(adminAlphaToken).toBeTruthy()

      const api = `${fullstack.backendURL}/api/v1/tenant`
      const headers = {
        Authorization: `Bearer ${adminAlphaToken}`,
        'Content-Type': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      }

      const settingsResp = await page.request.get(`${api}/settings`, { headers })
      const settingsJson = (await settingsResp.json()) as { config_version: number }
      const setTierResp = await page.request.put(`${api}/settings`, {
        headers,
        data: {
          expected_version: settingsJson.config_version,
          changes: [
            {
              key: 'analysis.model_access_levels',
              action: 'set',
              value: 'schema,summary,sample',
            },
            {
              key: 'analysis.model_tier_grants',
              action: 'set',
              value: JSON.stringify({ [primaryModelId]: 'sample', [backupModelId]: 'sample' }),
            },
          ],
        },
      })
      expect(setTierResp.status(), await setTierResp.text()).toBe(200)

      // 查出部门树与目标员工 ID（赵磊、李华、陈静）
      type DeptTreeNode = { department_id: string; name: string; children?: DeptTreeNode[] }
      const findDeptId = (node: DeptTreeNode | undefined, keyword: string): string | undefined => {
        if (!node) return undefined
        if (node.name.includes(keyword)) return node.department_id
        for (const child of node.children ?? []) {
          const hit = findDeptId(child, keyword)
          if (hit) return hit
        }
        return undefined
      }
      const deptResp = await page.request.get(`${api}/org/departments`, { headers })
      const deptTree = (await deptResp.json()) as { root: DeptTreeNode }
      sales1DeptId = requireValue(findDeptId(deptTree.root, '销售一部'), 'sales1DeptId')
      sales2DeptId = requireValue(findDeptId(deptTree.root, '销售二部'), 'sales2DeptId')

      const fetchEmpId = async (keyword: string): Promise<string> => {
        const r = await page.request.get(`${api}/users/employees?keyword=${encodeURIComponent(keyword)}`, { headers })
        const body = (await r.json()) as { items: Array<{ employee_id: string; employee_no: string }> }
        return requireValue(body.items.find((e) => e.employee_no === keyword)?.employee_id, keyword)
      }
      zhaoEmpId = await fetchEmpId('SUBJ_ZL')
      liEmpId = await fetchEmpId('SUBJ_LH')
      chenEmpId = await fetchEmpId('SUBJ_CJ')

      // 为赵磊（受限分析师，无组织读权）、李华（sales_1 部门组织读权+分析权）、陈静（合规审核员）分配对应角色
      const createAndAssignRole = async (
        code: string,
        name: string,
        perms: string[],
        empId: string,
        deptId: string,
        scopeType: 'department' | 'all' = 'department',
      ) => {
        const rRole = await page.request.post(`${api}/roles`, {
          headers,
          data: {
            code: `${code}_${RUN_TAG}`,
            name,
            permission_codes: perms,
            data_scope: { type: scopeType },
            field_policies: [],
          },
        })
        expect(rRole.status(), await rRole.text()).toBe(201)
        const roleId = ((await rRole.json()) as { role_id: string }).role_id
        const rAssign = await page.request.post(`${api}/roles/assignments`, {
          headers,
          data: { employee_id: empId, role_id: roleId, department_id: deptId },
        })
        expect(rAssign.status(), await rAssign.text()).toBe(201)
      }

      const analystPerms = [
        'analysis:dataset:read',
        'analysis:canvas:read',
        'analysis:canvas:manage',
        'analysis:canvas:execute',
        'ai:assistant:use',
      ]
      await createAndAssignRole('q401_zhao', 'Q401市场与渠道分析师', analystPerms, zhaoEmpId, sales2DeptId)
      await createAndAssignRole(
        'q401_li',
        'Q401地推经办分析师',
        [...analystPerms, 'user:employee:read', 'org:department:read'],
        liEmpId,
        sales1DeptId,
        'department',
      )
      await createAndAssignRole(
        'q401_chen',
        'Q401合规审核员',
        ['analysis:dataset:read', 'analysis:canvas:read', 'audit:log:read'],
        chenEmpId,
        sales1DeptId,
        'all',
      )

      // 通过正式员工创建接口构造前导零工号 '001'（张敏，销售一部）与隐藏销售二部员工 '002'（供场景二 Q56 验证）
      for (const empSpec of [
        {
          username: `q401_zm_${RUN_TAG}`,
          email: `q401_zm_${RUN_TAG}@example.com`,
          employee_no: '001',
          display_name: '张敏',
          primary_department_id: sales1DeptId,
        },
        {
          username: `q401_h2_${RUN_TAG}`,
          email: `q401_h2_${RUN_TAG}@example.com`,
          employee_no: '002',
          display_name: '二部隐藏地推',
          primary_department_id: sales2DeptId,
        },
      ]) {
        const rEmp = await page.request.post(`${api}/users/employees`, {
          headers,
          data: {
            account: {
              mode: 'new',
              username: empSpec.username,
              display_name: empSpec.display_name,
              email: empSpec.email,
            },
            employee_no: empSpec.employee_no,
            display_name: empSpec.display_name,
            primary_department_id: empSpec.primary_department_id,
          },
        })
        expect(rEmp.status(), await rEmp.text()).toBe(201)
      }

      expect(pageErrors).toEqual([])
      expect(consoleErrors).toEqual([])
    } finally {
      await ctx.close()
    }
  })

  test('场景一 · 合成市场采价：多批交换列序上传、双口径 20/22.5、可复核导出、动态自主探索暂停撤销、缺分母澄清与亮暗窄屏检查', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(240_000)
    const adminCtx = await openFreshContext(browser, fullstack.baseURL)
    const analystCtx = await openFreshContext(browser, fullstack.baseURL)
    const adminPage = await adminCtx.newPage()
    const analystPage = await analystCtx.newPage()
    adminPage.setDefaultTimeout(25_000)
    analystPage.setDefaultTimeout(25_000)
    const zhaoTokenTracker = trackLatestAccessToken(analystPage)

    const api = `${fullstack.backendURL}/api/v1/tenant`
    const adminHeaders = {
      Authorization: `Bearer ${adminAlphaToken}`,
      'Content-Type': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    }
    const capturePath = requireValue(fullstack.mockAiCapturePath, 'mockAiCapturePath')

    try {
      // 1A. 管理员在浏览器「数据集」页显式保存首批门店报价 CSV，并在批次弹窗内追加交换列序的批次 B
      await loginWithPasswordAndEnterTenant(adminPage, {
        username: seed.adminUsername,
        password: PASSWORDS.admin,
        alphaCode: TENANT_ALPHA_CODE,
        alphaName: seed.alphaName,
      })
      const adminErrs = trackConsoleAndPageErrors(adminPage)
      await clickSidebarMenuLink(adminPage, '租户工作区导航', '数据分析', '数据集')
      const adminDialog = adminPage.getByRole('dialog')

      const batchACsv = 'collect_id,city,brand,store,price\nR1,华东,星辰,甲,10\nR2,华东,星辰,甲,20\n'
      const batchBReorderedCsv = 'brand,city,collect_id,price,store\n星辰,华东,R1,10,甲\n星辰,华东,R3,30,乙\n'

      await adminPage.getByRole('button', { name: '保存文件数据集', exact: true }).click()
      await expect(adminDialog).toBeVisible()
      const [chooserA] = await Promise.all([
        adminPage.waitForEvent('filechooser'),
        adminDialog.getByRole('button', { name: /选择 \.xlsx/ }).click(),
      ])
      await chooserA.setFiles({
        name: 'market_batch_a.csv',
        mimeType: 'text/csv',
        buffer: Buffer.from(batchACsv, 'utf-8'),
      })
      await expect(adminDialog.getByText('字段结构与分析角色')).toBeVisible({ timeout: 15_000 })
      await adminDialog.getByLabel('数据集名称').fill('Q401市场采价两批集')
      await adminDialog.getByRole('button', { name: '保存到持久文件数据集', exact: true }).click()
      await expect(adminDialog).toHaveCount(0, { timeout: 15_000 })

      const marketRow = adminPage.getByRole('row').filter({ hasText: 'Q401市场采价两批集' })
      await expect(marketRow).toBeVisible({ timeout: 15_000 })

      // 追加列序互换的批次 B（brand,city,collect_id,price,store）
      await marketRow.getByRole('button', { name: '批次', exact: true }).click()
      await expect(adminDialog).toContainText('Q401市场采价两批集 · 批次与输入版本')
      const [chooserB] = await Promise.all([
        adminPage.waitForEvent('filechooser'),
        adminDialog.getByRole('button', { name: '选择批次文件', exact: true }).click(),
      ])
      await chooserB.setFiles({
        name: 'market_batch_b_reordered.csv',
        mimeType: 'text/csv',
        buffer: Buffer.from(batchBReorderedCsv, 'utf-8'),
      })
      await expect(adminDialog.getByRole('button', { name: '确认追加批次', exact: true })).toBeEnabled({
        timeout: 15_000,
      })
      await adminDialog.getByRole('button', { name: '确认追加批次', exact: true }).click()
      const batchList = adminDialog.getByRole('list', { name: '文件批次列表' })
      await expect(batchList.getByRole('listitem')).toHaveCount(2, { timeout: 15_000 })
      await adminDialog.getByRole('button', { name: '关闭', exact: true }).click()
      await expect(adminDialog).toHaveCount(0)

      // 五级授权弹窗授权赵磊（整表 + 组合 + 导出 + summary）
      await marketRow.getByRole('button', { name: '五级授权', exact: true }).click()
      await expect(adminDialog).toContainText('Q401市场采价两批集 · 五级数据授权策略')
      await selectProOptionByText(adminPage, adminDialog.getByRole('button', { name: /选择员工/ }), /赵磊/)
      await selectProOptionByText(adminPage, adminDialog.getByRole('button', { name: /行级范围模式/ }), /整表行范围/)
      await selectProOptionByText(adminPage, adminDialog.getByRole('button', { name: /模型访问档位/ }), /仅汇总结果/)
      await adminDialog.getByText('组合', { exact: true }).click()
      await adminDialog.getByText('导出', { exact: true }).click()
      await adminDialog.getByRole('button', { name: '加入策略列表' }).click()
      await adminDialog.getByRole('button', { name: '保存授权策略', exact: true }).click()
      await expect(adminDialog).toHaveCount(0, { timeout: 15_000 })

      // 查出市场采价数据集 ID，并准备多区域降价数据集供自主探索动态分支验收
      const dsListResp = await adminPage.request.get(`${api}/analysis/datasets?manage_view=true`, {
        headers: adminHeaders,
      })
      const dsList = (await dsListResp.json()) as { items: Array<{ id: string; name: string }> }
      const marketDsId = requireValue(dsList.items.find((d) => d.name === 'Q401市场采价两批集')?.id, 'marketDsId')

      const regionalCsv = [
        'region,brand,price',
        '华东,星辰,14',
        '华东,星辰,16',
        '华南,星辰,24',
        '华南,星辰,26',
        '华北,星辰,23',
        '华北,星辰,25',
      ].join('\n')
      const regDsResp = await adminPage.request.post(`${api}/analysis/datasets/file`, {
        headers: adminHeaders,
        data: {
          name: 'Q401多区域采价降价集',
          original_filename: 'regional_drop.csv',
          batch_label: '多区采价',
          xlsx: Buffer.from(regionalCsv, 'utf-8').toString('base64'),
          sheet: 'CSV',
          file_format: 'csv',
          selected_columns: [
            { index: 1, name: 'region', kind: 'dimension' },
            { index: 2, name: 'brand', kind: 'dimension' },
            { index: 3, name: 'price', kind: 'measure' },
          ],
        },
      })
      expect(regDsResp.status(), await regDsResp.text()).toBe(200)
      const regDsJson = (await regDsResp.json()) as { id: string; version: number }
      const regPolResp = await adminPage.request.put(`${api}/analysis/datasets/${regDsJson.id}/policies`, {
        headers: adminHeaders,
        data: {
          version: regDsJson.version,
          policies: [
            {
              grantee_type: 'employee',
              grantee_id: zhaoEmpId,
              effect: 'allow',
              row_scope_mode: 'all_rows',
              allowed_operations: ['read', 'run', 'combine'],
              model_access_level: 'summary',
            },
          ],
        },
      })
      expect(regPolResp.status(), await regPolResp.text()).toBe(200)

      // 1B. 赵磊登录并在浏览器运行双分支市场采价画布，核对 20 与 22.5 以及可复核导出
      await enterAlphaAfterFirstLogin(analystPage, {
        username: 'zhao_lei',
        initialPassword: seed.initialPasswords.zhao_lei,
        newPassword: PASSWORDS.zhaoLei,
        alphaCode: TENANT_ALPHA_CODE,
        alphaName: seed.alphaName,
      })
      const analystErrs = trackConsoleAndPageErrors(analystPage)
      const zhaoToken = zhaoTokenTracker.getToken()
      expect(zhaoToken).toBeTruthy()
      const zhaoHeaders = {
        Authorization: `Bearer ${zhaoToken}`,
        'Content-Type': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      }

      const marketCanvasResp = await analystPage.request.post(`${api}/analysis/canvases`, {
        headers: zhaoHeaders,
        data: {
          name: 'Q401市场采价双口径画布',
          definition: {
            schema_version: 2,
            nodes: [
              { id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: marketDsId } },
              {
                id: 'dedup',
                type: 'deduplicate',
                config_version: 1,
                config: { keys: ['collect_id'], order_by: 'collect_id', descending: false },
              },
              {
                id: 'agg_record',
                type: 'aggregate',
                config_version: 1,
                config: {
                  groups: [],
                  measures: [
                    { op: 'count', column: null, alias: 'quote_cnt' },
                    { op: 'avg', column: 'price', alias: 'record_avg' },
                  ],
                },
              },
              {
                id: 'agg_store',
                type: 'aggregate',
                config_version: 1,
                config: {
                  groups: ['store'],
                  measures: [{ op: 'avg', column: 'price', alias: 'store_avg' }],
                },
              },
              {
                id: 'agg_eq',
                type: 'aggregate',
                config_version: 1,
                config: {
                  groups: [],
                  measures: [{ op: 'avg', column: 'store_avg', alias: 'equal_weight_avg' }],
                },
              },
            ],
            edges: [
              edge('src', 'dedup'),
              edge('dedup', 'agg_record'),
              edge('dedup', 'agg_store'),
              edge('agg_store', 'agg_eq'),
            ],
          },
        },
      })
      expect(marketCanvasResp.status(), await marketCanvasResp.text()).toBe(200)
      const marketCanvasId = ((await marketCanvasResp.json()) as { id: string }).id

      await analystPage.goto(`/analysis/canvas/${marketCanvasId}`)
      await expect(analystPage.getByRole('button', { name: '运行画布', exact: true })).toBeVisible({ timeout: 15_000 })
      await analystPage.getByRole('button', { name: '运行画布', exact: true }).click()

      const resultRegion = analystPage.getByRole('region', { name: '节点结果' })
      // 核对等权均价节点（22.5）与按记录均价节点（20）
      await expect(resultRegion).toContainText('22.5', { timeout: 20_000 })
      const graphRegion = analystPage.getByRole('region', { name: '分析计划' })
      await graphRegion.locator('.react-flow__node').filter({ hasText: '汇总' }).first().click()
      await expect(resultRegion).toContainText('20', { timeout: 15_000 })

      // 触发后端可复核 CSV 导出并点击复核按钮验证「复核一致」
      const analystDialog = analystPage.getByRole('dialog')
      await analystPage.getByRole('button', { name: /导出节点.*结果表格/ }).click()
      await expect(analystDialog).toContainText('可复核表格导出')
      await selectProOptionByText(analystPage, analystPage.getByTestId('export-format-select'), /CSV 表格/)
      await analystPage.getByTestId('create-analysis-export-btn').click()
      await expect(analystPage.getByTestId('export-evidence-panel')).toBeVisible({ timeout: 20_000 })
      await analystPage.getByTestId('verify-analysis-export-btn').click()
      await expect(analystPage.getByTestId('verify-status-chip')).toContainText('复核一致', { timeout: 20_000 })
      await analystDialog.getByRole('button', { name: '关闭', exact: true }).click()
      await expect(analystDialog).toHaveCount(0)

      // 1C. 多区域降价画布：自主探索实时流式分支（汇总 -> 动态下钻华东）+ 暂停 + 撤销 + 正式画布零改动
      const regCanvasResp = await analystPage.request.post(`${api}/analysis/canvases`, {
        headers: zhaoHeaders,
        data: {
          name: 'Q401多区域降价探索画布',
          definition: {
            schema_version: 2,
            nodes: [{ id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: regDsJson.id } }],
            edges: [],
          },
        },
      })
      expect(regCanvasResp.status(), await regCanvasResp.text()).toBe(200)
      const regCanvasId = ((await regCanvasResp.json()) as { id: string }).id

      await analystPage.goto(`/analysis/canvas/${regCanvasId}`)
      await expect(analystPage.getByTestId('open-autonomous-explore-btn')).toBeVisible({ timeout: 15_000 })
      await analystPage.getByTestId('open-autonomous-explore-btn').click()
      await expect(analystPage.getByTestId('autonomous-explore-panel')).toBeVisible({ timeout: 15_000 })

      // 浅色/深色模式切换与 390px 窄屏无横向溢出核查
      await analystPage.evaluate(() => {
        document.documentElement.setAttribute('data-theme', 'brand-dark')
      })
      await expect(analystPage.getByTestId('autonomous-isolation-notice')).toBeVisible()
      await analystPage.evaluate(() => {
        document.documentElement.setAttribute('data-theme', 'brand-light')
      })

      await analystPage
        .getByTestId('autonomous-goal-input')
        .fill('按 region 分析 price 平均价格并对最低均价区域动态下钻')
      await analystPage.getByTestId('start-autonomous-task-btn').click()
      await expect(analystPage.getByTestId('autonomous-active-task')).toBeVisible({ timeout: 15_000 })

      // 单步 1（汇总）-> 单步 2（基于真实中间结果动态构建华东下钻筛选分支）-> 暂停 -> 撤销
      await analystPage.getByTestId('step-autonomous-task-btn').click()
      await expect(analystPage.getByTestId('autonomous-step-item-1')).toBeVisible({ timeout: 25_000 })
      await analystPage.getByTestId('step-autonomous-task-btn').click()
      await expect(analystPage.getByTestId('autonomous-step-item-2')).toBeVisible({ timeout: 25_000 })
      await expect(analystPage.getByTestId('autonomous-steps-list')).toContainText('华东')

      await analystPage.getByTestId('pause-autonomous-task-btn').click()
      await expect(analystPage.getByTestId('autonomous-task-status-chip')).toContainText('已暂停', { timeout: 15_000 })
      await analystPage.getByTestId('undo-autonomous-step-btn').click()
      await expect(analystPage.getByTestId('autonomous-step-item-2')).toContainText('已撤销', { timeout: 15_000 })
      // 确认正式画布仍为版本 1（零改动）
      await expect(analystPage.getByText('版本 1', { exact: true })).toBeVisible()

      // 关闭自主探索工作台，切到分析对话测试「门店覆盖率」缺失分母澄清（零模型调用）
      await analystPage
        .getByRole('button', { name: '关闭自主探索面板' })
        .or(analystPage.getByTestId('autonomous-side-workbench').getByRole('button', { name: '关闭' }))
        .first()
        .click()

      const chatPanel = analystPage.getByRole('region', { name: '分析对话' })
      if (!(await chatPanel.isVisible())) {
        await analystPage.getByRole('button', { name: '分析对话' }).click()
      }
      await expect(chatPanel).toBeVisible({ timeout: 15_000 })
      const capturesBeforeCov = readCaptureLines(capturePath).length
      const chatInput = chatPanel.getByPlaceholder('输入问题，或输入 / 选择快捷指令…')
      await chatInput.fill('帮我按区域统计门店覆盖率')
      await chatPanel.getByRole('button', { name: '发送', exact: true }).click()
      await expect(chatPanel).toContainText(/分母|目标门店|全集/, { timeout: 20_000 })
      expect(readCaptureLines(capturePath).length).toBe(capturesBeforeCov)

      // 窄屏零溢出检查
      await analystPage.setViewportSize({ width: 390, height: 844 })
      await expect
        .poll(() =>
          analystPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
        )
        .toBeLessThanOrEqual(2)
      await analystPage.setViewportSize({ width: 1440, height: 900 })

      expect(adminErrs.pageErrors).toEqual([])
      expect(adminErrs.consoleErrors).toEqual([])
      expect(analystErrs.pageErrors).toEqual([])
      expect(analystErrs.consoleErrors).toEqual([])
    } finally {
      await adminCtx.close()
      await analystCtx.close()
    }
  })

  test('场景二 · 合成地推采集：Q56 经办匹配（前导零 001、合计 60、未匹配保留、无扩权）与自然语言带条件提案', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(180_000)
    const liCtx = await openFreshContext(browser, fullstack.baseURL)
    const liPage = await liCtx.newPage()
    liPage.setDefaultTimeout(25_000)
    const liTokenTracker = trackLatestAccessToken(liPage)

    const api = `${fullstack.backendURL}/api/v1/tenant`
    const adminHeaders = {
      Authorization: `Bearer ${adminAlphaToken}`,
      'Content-Type': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    }
    const capturePath = requireValue(fullstack.mockAiCapturePath, 'mockAiCapturePath')

    try {
      const promoB1 = 'visit_id,handler_emp_no,region,channel,amount\nV1,001,华东,ka,10\nV2,001,华东,KA,20\n'
      const promoB2 = 'visit_id,handler_emp_no,region,channel,amount\nV3,乙,华东,cvs,30\n'
      const dsResp = await liPage.request.post(`${api}/analysis/datasets/file`, {
        headers: adminHeaders,
        data: {
          name: 'Q401地推采集主集',
          original_filename: 'promo_1.csv',
          batch_label: '第一批',
          xlsx: Buffer.from(promoB1, 'utf-8').toString('base64'),
          sheet: 'CSV',
          file_format: 'csv',
          selected_columns: [
            { index: 1, name: 'visit_id', kind: 'dimension' },
            { index: 2, name: 'handler_emp_no', kind: 'dimension' },
            { index: 3, name: 'region', kind: 'dimension' },
            { index: 4, name: 'channel', kind: 'dimension' },
            { index: 5, name: 'amount', kind: 'measure' },
          ],
        },
      })
      expect(dsResp.status(), await dsResp.text()).toBe(200)
      const dsJson = (await dsResp.json()) as { id: string; version: number }

      const appResp = await liPage.request.post(`${api}/analysis/datasets/${dsJson.id}/batches`, {
        headers: adminHeaders,
        data: {
          expected_version: dsJson.version,
          original_filename: 'promo_2.csv',
          batch_label: '第二批',
          xlsx: Buffer.from(promoB2, 'utf-8').toString('base64'),
          sheet: 'CSV',
          file_format: 'csv',
          selected_columns: [
            { index: 1, name: 'visit_id', kind: 'dimension' },
            { index: 2, name: 'handler_emp_no', kind: 'dimension' },
            { index: 3, name: 'region', kind: 'dimension' },
            { index: 4, name: 'channel', kind: 'dimension' },
            { index: 5, name: 'amount', kind: 'measure' },
          ],
        },
      })
      expect(appResp.status(), await appResp.text()).toBe(200)
      const appJson = (await appResp.json()) as { version: number }

      const polResp = await liPage.request.put(`${api}/analysis/datasets/${dsJson.id}/policies`, {
        headers: adminHeaders,
        data: {
          version: appJson.version,
          policies: [
            {
              grantee_type: 'employee',
              grantee_id: liEmpId,
              effect: 'allow',
              row_scope_mode: 'all_rows',
              allowed_operations: ['read', 'run', 'combine'],
              model_access_level: 'summary',
            },
          ],
        },
      })
      expect(polResp.status(), await polResp.text()).toBe(200)

      await enterAlphaAfterFirstLogin(liPage, {
        username: 'li_hua',
        initialPassword: seed.initialPasswords.li_hua,
        newPassword: PASSWORDS.liHua,
        alphaCode: TENANT_ALPHA_CODE,
        alphaName: seed.alphaName,
      })
      const liErrs = trackConsoleAndPageErrors(liPage)
      const liToken = liTokenTracker.getToken()
      expect(liToken).toBeTruthy()
      const liHeaders = {
        Authorization: `Bearer ${liToken}`,
        'Content-Type': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      }

      const promoCanvasResp = await liPage.request.post(`${api}/analysis/canvases`, {
        headers: liHeaders,
        data: {
          name: 'Q401地推经办匹配画布',
          definition: {
            schema_version: 2,
            nodes: [
              { id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: dsJson.id } },
              {
                id: 'm',
                type: 'org_match',
                config_version: 1,
                config: {
                  mode: 'employee_no',
                  left_key: 'handler_emp_no',
                  include_primary_department: true,
                },
              },
              {
                id: 'agg',
                type: 'aggregate',
                config_version: 1,
                config: {
                  groups: [],
                  measures: [
                    { op: 'count', column: null, alias: 'cnt' },
                    { op: 'sum', column: 'amount', alias: 'total_amount' },
                  ],
                },
              },
            ],
            edges: [edge('src', 'm'), edge('m', 'agg')],
          },
        },
      })
      expect(promoCanvasResp.status(), await promoCanvasResp.text()).toBe(200)
      const promoCanvasId = ((await promoCanvasResp.json()) as { id: string }).id

      await liPage.goto(`/analysis/canvas/${promoCanvasId}`)
      await expect(liPage.getByRole('button', { name: '运行画布', exact: true })).toBeVisible({ timeout: 15_000 })
      await liPage.getByRole('button', { name: '运行画布', exact: true }).click()

      const resultRegion = liPage.getByRole('region', { name: '节点结果' })
      // 汇总结果：3 条，合计 60
      await expect(resultRegion).toContainText('60', { timeout: 20_000 })
      // 切换点击「经办与部门匹配」节点，验证前导零 001、张敏、销售一部、未匹配行「乙」保留且零隐藏二部员工
      const graphRegion = liPage.getByRole('region', { name: '分析计划' })
      await graphRegion.locator('.react-flow__node').filter({ hasText: '经办与部门匹配' }).click()
      await expect(resultRegion).toContainText('001', { timeout: 15_000 })
      await expect(resultRegion).toContainText('张敏')
      await expect(resultRegion).toContainText('销售一部')
      await expect(resultRegion).toContainText('乙')
      await expect(resultRegion).not.toContainText('二部隐藏地推')

      // 自然语言带条件提问（走受控代号网关生成筛选+汇总差异提案）
      const nlCanvasResp = await liPage.request.post(`${api}/analysis/canvases`, {
        headers: liHeaders,
        data: {
          name: 'Q401地推自然语言画布',
          definition: {
            schema_version: 2,
            nodes: [{ id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: dsJson.id } }],
            edges: [],
          },
        },
      })
      expect(nlCanvasResp.status(), await nlCanvasResp.text()).toBe(200)
      const nlCanvasId = ((await nlCanvasResp.json()) as { id: string }).id

      await liPage.goto(`/analysis/canvas/${nlCanvasId}`)
      const chatPanel = liPage.getByRole('region', { name: '分析对话' })
      if (!(await chatPanel.isVisible())) {
        await liPage.getByRole('button', { name: '分析对话' }).click()
      }
      await expect(chatPanel).toBeVisible({ timeout: 15_000 })
      const capturesBeforeNl = readCaptureLines(capturePath).length
      await chatPanel.getByPlaceholder('输入问题，或输入 / 选择快捷指令…').fill('只看华东按 channel 统计 amount 总和')
      await chatPanel.getByRole('button', { name: '发送', exact: true }).click()
      await expect(chatPanel.getByRole('region', { name: '画布改动提案' })).toBeVisible({ timeout: 25_000 })

      const nlCaptures = readCaptureLines(capturePath).slice(capturesBeforeNl).join('\n')
      expect(nlCaptures.length).toBeGreaterThan(0)
      for (const rawSecret of ['华东', 'amount', 'channel', 'handler_emp_no', '二部隐藏地推']) {
        expect(nlCaptures).not.toContain(rawSecret)
      }

      expect(liErrs.pageErrors).toEqual([])
      expect(liErrs.consoleErrors).toEqual([])
    } finally {
      await liCtx.close()
    }
  })

  test('场景三 · 合成渠道销售：外部只读 PG 五级授权、复杂跨源先确认、计算证据、访问记录与全流程零敏感泄露', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(240_000)
    externalDb = createExternalChannelSalesDb(RUN_TAG)
    const zhaoCtx = await openFreshContext(browser, fullstack.baseURL)
    const zhaoPage = await zhaoCtx.newPage()
    zhaoPage.setDefaultTimeout(25_000)
    const zhaoTokenTracker = trackLatestAccessToken(zhaoPage)

    const api = `${fullstack.backendURL}/api/v1/tenant`
    const adminHeaders = {
      Authorization: `Bearer ${adminAlphaToken}`,
      'Content-Type': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    }
    const capturePath = requireValue(fullstack.mockAiCapturePath, 'mockAiCapturePath')

    try {
      // 3A. 创建无部门外部只读 PG 数据源、双数据集及五级授权策略
      const srcResp = await zhaoPage.request.post(`${api}/data-sources`, {
        headers: adminHeaders,
        data: {
          code: `q401_ch_pg_${RUN_TAG}`,
          name: 'Q401渠道销售外部库',
          db_kind: 'postgresql',
          host: externalDb.host,
          port: externalDb.port,
          database_name: externalDb.databaseName,
          schema_name: 'public',
          username: externalDb.username,
          password: externalDb.password,
          ssl_mode: 'disable',
          allowed_tables: ['channel_sales', 'channel_targets'],
        },
      })
      expect(srcResp.status(), await srcResp.text()).toBe(201)
      const sourceId = ((await srcResp.json()) as { id: string }).id

      const salesDsResp = await zhaoPage.request.post(`${api}/analysis/datasets`, {
        headers: adminHeaders,
        data: {
          name: '渠道销售明细表',
          definition: {
            kind: 'external',
            external: {
              source_id: sourceId,
              table: 'channel_sales',
              person_related: false,
              columns: {
                dealer_code: 'dimension',
                region: 'dimension',
                dealer_phone: 'dimension',
                secret_margin: 'measure',
                sales_amount: 'measure',
              },
            },
          },
        },
      })
      expect(salesDsResp.status(), await salesDsResp.text()).toBe(200)
      const salesDsId = ((await salesDsResp.json()) as { id: string }).id

      const targetDsResp = await zhaoPage.request.post(`${api}/analysis/datasets`, {
        headers: adminHeaders,
        data: {
          name: '渠道销售目标表',
          definition: {
            kind: 'external',
            external: {
              source_id: sourceId,
              table: 'channel_targets',
              person_related: false,
              columns: {
                dealer_code: 'dimension',
                target_amount: 'measure',
              },
            },
          },
        },
      })
      expect(targetDsResp.status(), await targetDsResp.text()).toBe(200)
      const targetDsId = ((await targetDsResp.json()) as { id: string }).id

      const pvSales = (
        (await (
          await zhaoPage.request.get(`${api}/analysis/datasets/${salesDsId}/policies`, { headers: adminHeaders })
        ).json()) as { version: number }
      ).version
      const polSalesResp = await zhaoPage.request.put(`${api}/analysis/datasets/${salesDsId}/policies`, {
        headers: adminHeaders,
        data: {
          version: pvSales,
          policies: [
            {
              grantee_type: 'employee',
              grantee_id: zhaoEmpId,
              effect: 'allow',
              row_scope_mode: 'business_key',
              row_scope_config: { filters: [{ column: 'region', values: ['华东'] }] },
              field_policies: { secret_margin: 'hide', dealer_phone: 'mask' },
              allowed_operations: ['read', 'run', 'combine'],
              model_access_level: 'sample',
            },
            {
              grantee_type: 'employee',
              grantee_id: chenEmpId,
              effect: 'allow',
              row_scope_mode: 'business_key',
              row_scope_config: { filters: [{ column: 'region', values: ['华东'] }] },
              field_policies: { secret_margin: 'hide', dealer_phone: 'mask' },
              allowed_operations: ['read'],
              model_access_level: 'schema',
            },
          ],
        },
      })
      expect(polSalesResp.status(), await polSalesResp.text()).toBe(200)

      const pvTargets = (
        (await (
          await zhaoPage.request.get(`${api}/analysis/datasets/${targetDsId}/policies`, { headers: adminHeaders })
        ).json()) as { version: number }
      ).version
      const polTargetsResp = await zhaoPage.request.put(`${api}/analysis/datasets/${targetDsId}/policies`, {
        headers: adminHeaders,
        data: {
          version: pvTargets,
          policies: [
            {
              grantee_type: 'employee',
              grantee_id: zhaoEmpId,
              effect: 'allow',
              row_scope_mode: 'all_rows',
              allowed_operations: ['read', 'run', 'combine'],
              model_access_level: 'sample',
            },
            {
              grantee_type: 'employee',
              grantee_id: chenEmpId,
              effect: 'allow',
              row_scope_mode: 'all_rows',
              allowed_operations: ['read'],
              model_access_level: 'schema',
            },
          ],
        },
      })
      expect(polTargetsResp.status(), await polTargetsResp.text()).toBe(200)

      // 3B. 赵磊登录进入双表渠道销售画布 -> 运行验证仅华东 600，零华南/隐藏列/原手机号
      await loginWithPasswordAndEnterTenant(zhaoPage, {
        username: 'zhao_lei',
        password: PASSWORDS.zhaoLei,
        alphaCode: TENANT_ALPHA_CODE,
        alphaName: seed.alphaName,
      })
      const zhaoErrs = trackConsoleAndPageErrors(zhaoPage)
      const zhaoToken = zhaoTokenTracker.getToken()
      expect(zhaoToken).toBeTruthy()
      const zhaoHeaders = {
        Authorization: `Bearer ${zhaoToken}`,
        'Content-Type': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      }

      const salesCanvasResp = await zhaoPage.request.post(`${api}/analysis/canvases`, {
        headers: zhaoHeaders,
        data: {
          name: 'Q401渠道销售华东画布',
          definition: {
            schema_version: 2,
            nodes: [
              { id: 'src_s', type: 'dataset', config_version: 1, config: { dataset_id: salesDsId } },
              { id: 'src_t', type: 'dataset', config_version: 1, config: { dataset_id: targetDsId } },
              {
                id: 'agg_east',
                type: 'aggregate',
                config_version: 1,
                config: {
                  groups: ['region'],
                  measures: [
                    { op: 'count', column: null, alias: 'dealer_cnt' },
                    { op: 'sum', column: 'sales_amount', alias: 'total_sales' },
                  ],
                },
              },
            ],
            edges: [edge('src_s', 'agg_east')],
          },
        },
      })
      expect(salesCanvasResp.status(), await salesCanvasResp.text()).toBe(200)
      const salesCanvasId = ((await salesCanvasResp.json()) as { id: string }).id

      await zhaoPage.goto(`/analysis/canvas/${salesCanvasId}`)
      await expect(zhaoPage.getByRole('button', { name: '运行画布', exact: true })).toBeVisible({ timeout: 15_000 })
      await zhaoPage.getByRole('button', { name: '运行画布', exact: true }).click()

      const resultRegion = zhaoPage.getByRole('region', { name: '节点结果' })
      await expect(resultRegion).toContainText('600', { timeout: 20_000 })
      await expect(resultRegion).toContainText('华东')
      await expect(resultRegion).not.toContainText('华南')
      await expect(resultRegion).not.toContainText('9000')
      await expect(resultRegion).not.toContainText('secret_margin')
      await expect(resultRegion).not.toContainText('13800138001')

      // 3C. 复杂跨源关联先出 Q18 待确认方案大纲（确认前零模型调用），确认后生成差异提案
      const chatPanel = zhaoPage.getByRole('region', { name: '分析对话' })
      if (!(await chatPanel.isVisible())) {
        await zhaoPage.getByRole('button', { name: '分析对话' }).click()
      }
      await expect(chatPanel).toBeVisible({ timeout: 15_000 })
      const capturesBeforeOutline = readCaptureLines(capturePath).length
      await chatPanel
        .getByPlaceholder('输入问题，或输入 / 选择快捷指令…')
        .fill('把渠道销售明细表和渠道销售目标表按 dealer_code 关联，再按 region 汇总 sales_amount 总和')
      await chatPanel.getByRole('button', { name: '发送', exact: true }).click()

      const confirmPlanBtn = chatPanel.getByRole('button', { name: '确认方案并生成提案', exact: true })
      await expect(confirmPlanBtn).toBeVisible({ timeout: 20_000 })
      // 核心断言：复杂计划待确认大纲阶段零模型调用
      expect(readCaptureLines(capturePath).length).toBe(capturesBeforeOutline)

      await confirmPlanBtn.click()
      await expect(chatPanel.getByRole('region', { name: '画布改动提案' })).toBeVisible({ timeout: 25_000 })

      // 3D. 选中已运行的华东汇总节点发起汇总解读 -> 核对可展开计算证据明细
      const graphRegion = zhaoPage.getByRole('region', { name: '分析计划' })
      await graphRegion.locator('.react-flow__node').filter({ hasText: '汇总' }).click()
      await chatPanel.getByPlaceholder('输入问题，或输入 / 选择快捷指令…').fill('解读本次汇总结果')
      await chatPanel.getByRole('button', { name: '发送', exact: true }).click()
      const evBox = chatPanel.getByTestId('chat-calc-evidence-box')
      await expect(evBox).toBeVisible({ timeout: 25_000 })
      await chatPanel.getByTestId('chat-calc-evidence-toggle-btn').click()
      await expect(chatPanel.getByTestId('chat-calc-evidence-details')).toContainText('渠道销售明细表')

      // 3E. 打开模型访问记录弹窗并检查统计、列表与暗色主题渲染
      await zhaoPage.getByTestId('open-model-access-records-btn').click()
      const recModal = zhaoPage.getByTestId('model-access-records-modal')
      await expect(recModal).toBeVisible({ timeout: 15_000 })
      await expect(recModal.getByTestId('records-list')).toBeVisible({ timeout: 15_000 })
      await expect(recModal.getByTestId('records-total-count')).not.toContainText('0 条')

      await zhaoPage.evaluate(() => {
        document.documentElement.setAttribute('data-theme', 'brand-dark')
      })
      await expect(recModal).toBeVisible()
      await zhaoPage.evaluate(() => {
        document.documentElement.setAttribute('data-theme', 'brand-light')
      })
      await recModal.getByRole('button', { name: '关闭', exact: true }).click()
      await expect(recModal).toHaveCount(0)

      // 3F. 全流程模拟网关外发报文零敏感泄露总检
      const allCaptures = readCaptureLines(capturePath).join('\n')
      expect(allCaptures.length).toBeGreaterThan(0)
      for (const secret of [
        '91.50',
        '88.20',
        '77.77',
        '13800138001',
        '13800138002',
        '13900139003',
        '9000',
        '华南',
        'secret_margin',
        '二部隐藏地推',
      ]) {
        expect(allCaptures).not.toContain(secret)
      }

      expect(zhaoErrs.pageErrors).toEqual([])
      expect(zhaoErrs.consoleErrors).toEqual([])
    } finally {
      await zhaoCtx.close()
    }
  })
})
