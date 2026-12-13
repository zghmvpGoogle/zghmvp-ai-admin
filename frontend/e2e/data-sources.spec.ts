import { spawnSync } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { expect, test as base, type Browser, type BrowserContext, type Page } from '@playwright/test'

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
        dbPrefix: 'zghmvp_e2e_v2p4',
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
const TENANT_ALPHA_CODE = `e2e_v2p4_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_v2p4_b_${RUN_TAG}`
const ADMIN_NEW_PASSWORD = `Admin!V2P42026#${RUN_TAG}`

function requireTestPgAdminUrl(): string {
  const url = process.env.TEST_POSTGRES_ADMIN_URL?.trim()
  if (!url) {
    throw new Error('缺少 TEST_POSTGRES_ADMIN_URL 环境变量，无法创建 E2E 外部业务测试库')
  }
  return url
}

function createExternalBizDatabase(runTag: string): ExternalBizDbInfo {
  const adminUrl = requireTestPgAdminUrl()
  const dbName = `e2e_biz_sales_${runTag}`
  const roUser = `e2e_biz_ro_${runTag}`
  const roPass = `BizE2ePass#${runTag}99`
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
            CREATE TABLE monthly_sales_metrics (
                employee_no VARCHAR(32) NOT NULL,
                department_code VARCHAR(32) NOT NULL,
                sales_actual DOUBLE PRECISION NOT NULL,
                sales_target DOUBLE PRECISION NOT NULL
            )
        """))
        conn.execute(text("""
            CREATE TABLE secret_unlisted_table (
                id INT PRIMARY KEY,
                note VARCHAR(64)
            )
        """))
        conn.execute(text("INSERT INTO monthly_sales_metrics VALUES ('R1','东区',80,100)"))
        conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{ro_user}"'))
        conn.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{ro_user}"'))
finally:
    biz_eng.dispose()

print(json.dumps({
    "host": admin_url.host or "localhost",
    "port": int(admin_url.port or 5432),
    "databaseName": db_name,
    "username": ro_user,
    "password": ro_pass,
}))
`
  const res = spawnSync('uv', ['run', 'python', '-c', pyCode, adminUrl, dbName, roUser, roPass], {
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

async function assertMultiViewportAndTheme(page: Page, scopeLabel: string): Promise<void> {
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
    expect(metrics.maxRowHeight, `${scopeLabel} ${label}: 表格行高不应异常膨胀`).toBeLessThanOrEqual(96)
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
  const aiToggle = page.getByRole('button', { name: /AI 助手/ })
  if ((await aiToggle.count()) > 0) {
    await aiToggle.first().click()
    await check('1280px+AI侧栏')
    await aiToggle.first().click()
  } else {
    await check('1280px')
  }

  await page.setViewportSize({ width: 1024, height: 768 })
  await check('1024px')

  await page.setViewportSize({ width: 768, height: 900 })
  await check('768px')

  await page.setViewportSize({ width: 1440, height: 900 })
}

test.describe.serial('租户只读业务数据源管理全栈 E2E 闭环', () => {
  let seed: OrgAuthGoldenSeedResult
  let bizDb: ExternalBizDbInfo | null = null

  test.beforeAll(async ({ browser, fullstack }) => {
    test.setTimeout(150_000)
    bizDb = createExternalBizDatabase(RUN_TAG)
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

  test.afterAll(() => {
    dropExternalBizDatabase(bizDb)
  })

  test('新建业务数据源 -> 只读测试连接 -> 探测白名单表结构 -> 停用/启用 -> 多视口与亮暗模式校验', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)
    if (!bizDb) {
      throw new Error('外部业务测试库未初始化')
    }

    const ctx = await openFreshContext(browser, fullstack.baseURL)
    const page = await ctx.newPage()

    try {
      await page.goto('/login')
      await page.getByPlaceholder('请输入用户名或邮箱').fill(seed.adminUsername)
      await page.getByPlaceholder('请输入密码').fill(ADMIN_NEW_PASSWORD)
      await page.getByRole('button', { name: '登录' }).click()
      await enterTenantFromWorkspaceSelect(page, TENANT_ALPHA_CODE)
      const { pageErrors, consoleErrors } = trackBrowserErrors(page)

      // 1. 通过“数据分析 → 数据源”侧栏进入页面
      await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '数据源')
      await expect(page).toHaveURL(/\/analysis\/data-sources/, { timeout: 15_000 })
      await expect(page.getByRole('heading', { name: '业务数据源管理' })).toBeVisible()

      // 2. 打开居中新建弹窗，先预检连接再创建业务数据源
      await page.getByRole('button', { name: '新建数据源' }).click()
      const createDialog = page.getByRole('dialog')
      await expect(createDialog).toBeVisible()

      await createDialog.getByLabel(/数据源编码/).fill('e2e_sales_dw')
      await createDialog.getByLabel(/数据源名称/).fill('E2E 销售只读数仓')
      await createDialog.getByLabel(/PostgreSQL 主机地址/).fill(bizDb.host)
      const portInput = createDialog.locator('#ds-port-input')
      await portInput.fill(String(bizDb.port))
      await portInput.blur()
      await createDialog.getByLabel(/业务数据库名/).fill(bizDb.databaseName)
      await createDialog.getByLabel(/只读账号/).fill(bizDb.username)
      await createDialog.getByLabel(/只读密码/).fill(bizDb.password)
      await selectProOptionByText(page, createDialog.getByRole('button', { name: /SSL 连接模式/ }), '不启用 SSL')
      await createDialog.getByLabel(/允许访问的白名单表/).fill('monthly_sales_metrics')
      await createDialog.getByLabel(/用途说明/).fill('端到端验证只读连接与白名单结构探测')

      await createDialog.getByRole('button', { name: '测试连接' }).click()
      await expect(createDialog.getByText('只读连接测试通过')).toBeVisible({ timeout: 15_000 })

      await createDialog.getByRole('button', { name: '创建数据源' }).click()
      await expect(page.getByText('已新建业务数据源「E2E 销售只读数仓」')).toBeVisible({ timeout: 15_000 })

      const targetRow = page.locator('tbody tr', { hasText: 'E2E 销售只读数仓' })
      await expect(targetRow).toBeVisible()
      // 页面绝不展示密码明文
      await expect(page.locator('body')).not.toContainText(bizDb.password)
      await expect(targetRow).toContainText(`••••••••${bizDb.password.slice(-4)}`)

      // 3. 行内“测试连接” -> 居中测试反馈弹窗
      await targetRow.getByRole('button', { name: '测试连接' }).click()
      const testDialog = page.getByRole('dialog')
      await expect(testDialog.getByRole('heading', { name: '只读连接测试成功' })).toBeVisible({ timeout: 15_000 })
      await testDialog.getByRole('button', { name: '知道了' }).click()
      await expect(targetRow.getByText('连接正常')).toBeVisible()

      // 4. 行内“表结构” -> 居中白名单表结构弹窗（仅含 monthly_sales_metrics，不含 secret_unlisted_table）
      await targetRow.getByRole('button', { name: '表结构' }).click()
      const schemaDialog = page.getByRole('dialog')
      await expect(schemaDialog.getByText('monthly_sales_metrics', { exact: true }).first()).toBeVisible({
        timeout: 15_000,
      })
      await expect(schemaDialog.getByText('employee_no')).toBeVisible()
      await expect(schemaDialog.getByText('sales_actual')).toBeVisible()
      await expect(schemaDialog).not.toContainText('secret_unlisted_table')
      await schemaDialog.getByRole('button', { name: '关闭' }).click()

      // 5. 停用 -> 启用状态切换
      await targetRow.getByRole('button', { name: '停用' }).click()
      const disableConfirm = page.getByRole('alertdialog')
      await disableConfirm.getByRole('button', { name: '确认停用' }).click()
      await expect(page.getByText('已停用业务数据源「E2E 销售只读数仓」')).toBeVisible({ timeout: 15_000 })
      await expect(targetRow.getByText('已停用')).toBeVisible()

      await targetRow.getByRole('button', { name: '启用' }).click()
      const enableConfirm = page.getByRole('alertdialog')
      await enableConfirm.getByRole('button', { name: '确认启用' }).click()
      await expect(page.getByText('已启用业务数据源「E2E 销售只读数仓」')).toBeVisible({ timeout: 15_000 })
      await expect(targetRow.getByText('已启用')).toBeVisible()

      // 6. 多视口与亮暗模式、AI 侧栏打开时布局自检
      await assertMultiViewportAndTheme(page, '数据源管理页')

      await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '数据集')
      await page.getByRole('button', { name: '新建数据集' }).click()
      const editor = page.getByRole('dialog')
      await editor.getByLabel('数据集名称').fill('员工分布')
      await expect
        .poll(async () => {
          const box = await editor.boundingBox()
          return box ? Math.abs(box.x + box.width / 2 - 720) : 999
        })
        .toBeLessThan(4)
      await editor.getByRole('button', { name: '保存' }).click()
      const dataset = page.locator('tbody tr', { hasText: '员工分布' })
      await expect(dataset).toContainText('员工')
      await expect(dataset.locator('td').last()).toHaveCSS('position', 'sticky')
      await dataset.getByRole('button', { name: '结构' }).click()
      await expect(editor).toContainText('department_name')
      await expect(editor).not.toContainText('employee_no')
      await editor.getByRole('button', { name: '关闭' }).click()
      await assertMultiViewportAndTheme(page, '数据集')
      await page.setViewportSize({ width: 375, height: 812 })
      await expect(dataset.getByRole('button', { name: '编辑' })).toBeVisible()
      await dataset.getByRole('button', { name: '编辑' }).click()
      await editor.getByLabel('数据集名称').fill('员工分布修订')
      await editor.getByRole('button', { name: '保存' }).click()
      await expect(dataset).toContainText('员工分布修订')
      await dataset.getByRole('button', { name: '删除' }).click()
      await editor.getByRole('button', { name: '确认删除' }).click()
      await expect(dataset).toHaveCount(0)
      await page.setViewportSize({ width: 1280, height: 800 })
      await page.getByRole('button', { name: '新建数据集' }).click()
      await editor.getByLabel('数据集名称').fill('销售数据')
      await selectProOptionByText(page, editor.getByRole('button', { name: /来源/ }), '外部只读表')
      const sourceSearch = editor.getByRole('searchbox', { name: '搜索数据源' })
      await sourceSearch.fill('no_such_source')
      await sourceSearch.press('Enter')
      await expect(editor.getByText('没有匹配的启用数据源')).toBeVisible()
      await sourceSearch.fill('e2e_sales_dw')
      await editor.getByRole('button', { name: '查询', exact: true }).click()
      await selectProOptionByText(page, editor.getByRole('button', { name: /只读数据源/ }), 'E2E 销售只读数仓')
      await selectProOptionByText(page, editor.getByRole('button', { name: /白名单表/ }), 'monthly_sales_metrics')
      await selectProOptionByText(page, editor.getByRole('button', { name: /工号列/ }), 'employee_no')
      await selectProOptionByText(page, editor.getByRole('button', { name: /sales_actual/ }), '度量')
      await selectProOptionByText(page, editor.getByRole('button', { name: /授权对象/ }), '部门')
      await selectProOptionByText(page, editor.getByRole('button', { name: /添加协作者/ }), '销售一部')
      await selectProOptionByText(page, editor.getByRole('button', { name: /协作权限/ }), '可编辑')
      await editor.getByRole('button', { name: '保存' }).click()
      const external = page.locator('tbody tr', { hasText: '销售数据' })
      await expect(external).toContainText('外部只读表')
      await external.getByRole('button', { name: '编辑' }).click()
      await expect(editor).toContainText('部门 · 销售一部')
      await expect(editor.getByRole('button', { name: /只读数据源/ })).toContainText('E2E 销售只读数仓')
      await page.setViewportSize({ width: 375, height: 812 })
      await expect(sourceSearch).toBeVisible()
      await expect.poll(() => editor.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(2)
      await page.setViewportSize({ width: 1280, height: 800 })
      await editor.getByRole('button', { name: '取消' }).click()
      await external.getByRole('button', { name: '结构' }).click()
      await expect(editor).toContainText('sales_actual')
      await expect(editor).not.toContainText('employee_no')
      await expect(editor).not.toContainText('sales_target')
      await editor.getByRole('button', { name: '关闭' }).click()
      expect(pageErrors, '页面不应出现未捕获 JS 异常').toEqual([])
      expect(consoleErrors, '控制台不应出现 error 日志').toEqual([])
    } finally {
      await ctx.close()
    }
  })
})
