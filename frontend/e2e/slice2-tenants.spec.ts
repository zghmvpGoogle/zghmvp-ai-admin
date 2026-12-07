import { randomBytes } from 'node:crypto'
import { existsSync, readFileSync } from 'node:fs'

import {
  expect,
  test as base,
  type Browser,
  type BrowserContext,
  type Locator,
  type Page,
  type Response,
} from '@playwright/test'

import { isProcessGroupAlive, startFullstackEnv, type FullstackEnv } from './support/fullstack-harness'
import { fillProDateTimePicker } from './support/ui-helpers'

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_slice2',
        startWorker: true,
      })
      try {
        await provide(env)
      } finally {
        await env.stop()
      }
    },
    { scope: 'worker', timeout: 120_000 },
  ],
})

const RUN_TAG = randomBytes(3).toString('hex')

const PLATFORM_ADMIN = {
  username: `s2_admin_${RUN_TAG}`,
  displayName: '平台运维验收员',
  email: `s2_admin_${RUN_TAG}@example.com`,
  newPassword: `PlatAdmin!2026#${RUN_TAG}`,
} as const

const PLAN_BASIC = {
  code: `basic_${RUN_TAG}`,
  name: '基础验收套餐',
} as const

const PLAN_PRO = {
  code: `pro_${RUN_TAG}`,
  name: '专业验收套餐',
} as const

const TENANT_A = {
  code: `e2e_a_${RUN_TAG}`,
  name: '验收租户阿尔法',
  adminUsername: `alpha_adm_${RUN_TAG}`,
  adminDisplayName: '张阿尔法',
  adminEmail: `alpha_adm_${RUN_TAG}@example.com`,
  adminNewPassword: `TenantA!2026#${RUN_TAG}`,
} as const

const TENANT_B = {
  code: `e2e_b_${RUN_TAG}`,
  name: '验收租户贝塔',
  adminUsername: `beta_adm_${RUN_TAG}`,
  adminDisplayName: '李贝塔',
  adminEmail: `beta_adm_${RUN_TAG}@example.com`,
} as const

const TENANT_C = {
  code: `e2e_c_${RUN_TAG}`,
  name: '验收租户伽马',
  adminUsername: `gamma_adm_${RUN_TAG}`,
  adminDisplayName: '王伽马',
  adminEmail: `gamma_adm_${RUN_TAG}@example.com`,
} as const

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

async function submitLoginForm(page: Page, login: string, password: string): Promise<Response> {
  await page.getByPlaceholder('请输入用户名或邮箱').fill(login)
  await page.getByPlaceholder('请输入密码').fill(password)

  const responsePromise = page.waitForResponse(
    (res) => res.url().endsWith('/api/v1/session/login') && res.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '登录' }).click()
  return responsePromise
}

async function loginAsPlatformAdmin(page: Page): Promise<void> {
  await page.goto('/login')
  await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()

  const loginResp = await submitLoginForm(page, PLATFORM_ADMIN.username, PLATFORM_ADMIN.newPassword)
  expect(loginResp.status()).toBe(200)

  await expect(page).toHaveURL(/\/platform\/admins(?:\?.*)?$/)
  await expect(page.getByRole('grid', { name: '平台管理员列表' })).toBeVisible()
}

async function createPlanViaUi(page: Page, input: { code: string; name: string }): Promise<void> {
  await page.getByRole('link', { name: '功能套餐' }).click()
  await expect(page).toHaveURL(/\/platform\/plans(?:\?.*)?$/)

  const plansTable = page.getByRole('grid', { name: '功能套餐列表' })
  await expect(plansTable).toBeVisible()

  await page.getByRole('button', { name: '新建套餐' }).first().click()
  const drawer = page.getByRole('dialog')
  await expect(drawer.getByRole('heading', { name: '新建功能套餐' })).toBeVisible()

  await drawer.getByPlaceholder('如 basic、pro_team').fill(input.code)
  await drawer.getByPlaceholder('如 基础套餐、企业版').fill(input.name)

  const createPlanRespPromise = page.waitForResponse(
    (res) => res.url().endsWith('/api/v1/platform/plans') && res.request().method() === 'POST',
  )
  await drawer.getByRole('button', { name: '确认创建' }).click()
  expect((await createPlanRespPromise).status()).toBe(201)

  await expect(drawer).toBeHidden()
  const planRow = plansTable.getByRole('row').filter({ hasText: input.code })
  await expect(planRow).toBeVisible()
  await expect(planRow).toContainText(input.name)
  await expect(planRow).toContainText('启用')
}

async function selectHeroUiOption(
  page: Page,
  container: Locator,
  triggerName: RegExp,
  optionText: string,
): Promise<void> {
  await container.getByRole('button', { name: triggerName }).click()
  const option = page.getByRole('option', { name: new RegExp(optionText) })
  await expect(option).toBeVisible()
  await option.click()
}

async function startTenantProvisioningWithNewAdmin(
  page: Page,
  input: {
    code: string
    name: string
    planCode: string
    adminUsername: string
    adminDisplayName: string
    adminEmail: string
  },
): Promise<string> {
  await page.getByRole('button', { name: '开通租户' }).click()
  const createDrawer = page.getByRole('dialog')
  await expect(createDrawer.getByRole('heading', { name: '开通租户' })).toBeVisible()

  await createDrawer.getByPlaceholder('如 alpha、sales_team').fill(input.code)
  await createDrawer.getByPlaceholder('如 阿尔法事业部').fill(input.name)

  await selectHeroUiOption(page, createDrawer, /绑定套餐|请选择启用中的功能套餐/, input.planCode)

  await createDrawer.getByText('新建账号', { exact: true }).click()
  await expect(createDrawer.getByRole('radio', { name: '新建账号' })).toBeChecked()

  await createDrawer.getByPlaceholder('如 alpha_admin', { exact: true }).fill(input.adminUsername)
  await createDrawer.getByPlaceholder('如 张明', { exact: true }).fill(input.adminDisplayName)
  await createDrawer.getByPlaceholder('如 alpha_admin@example.com', { exact: true }).fill(input.adminEmail)

  const createTenantRespPromise = page.waitForResponse(
    (res) => res.url().endsWith('/api/v1/platform/tenants') && res.request().method() === 'POST',
  )
  await createDrawer.getByRole('button', { name: '提交开通' }).click()
  const createResp = await createTenantRespPromise
  expect(createResp.status()).toBe(202)

  // 一次性初始密码弹窗展示密码，关闭后必须从 DOM 中彻底销毁
  const passwordModal = page.getByRole('dialog')
  await expect(passwordModal.getByRole('heading', { name: '初始管理员密码已生成' })).toBeVisible()

  const passwordLocator = passwordModal.getByTestId('initial-admin-password-value')
  await expect(passwordLocator).toBeVisible()
  const oneTimePassword = (await passwordLocator.textContent())?.trim() ?? ''
  expect(oneTimePassword.length).toBeGreaterThanOrEqual(12)

  await passwordModal.getByRole('button', { name: '我已保存，关闭' }).click()
  await expect(page.getByTestId('initial-admin-password-value')).toHaveCount(0)

  // 关闭一次性密码弹窗后自动打开 6 步开通进度抽屉，且页面源码中不再残留明文密码
  const progressDrawer = page.getByRole('dialog')
  await expect(progressDrawer.getByRole('heading', { name: '租户开通进度' })).toBeVisible()
  expect(await page.content()).not.toContain(oneTimePassword)

  return oneTimePassword
}

test.describe.serial('业务第二切片（Slice 2）全栈端到端验收（真实 uvicorn + worker + PostgreSQL 18）', () => {
  let tenantAInitialPassword = ''

  test('场景 1：登录平台管理 → 新建套餐 → 开通租户 A（新建管理员并校验一次性密码消失）→ worker 走完 6 步变为已就绪', async ({
    browser,
    fullstack,
  }) => {
    expect(fullstack.workerPid).not.toBeNull()
    expect(isProcessGroupAlive(fullstack.workerPid)).toBe(true)
    expect(fullstack.workerLogPath).not.toBeNull()

    const createdAdmin = await fullstack.createPlatformAdmin({
      username: PLATFORM_ADMIN.username,
      displayName: PLATFORM_ADMIN.displayName,
      email: PLATFORM_ADMIN.email,
    })

    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await context.newPage()
      const pageErrors = trackPageErrors(page)

      // 1. 首次登录平台管理员并完成强制改密，自动进入平台工作区
      await page.goto('/login')
      const loginResp = await submitLoginForm(page, createdAdmin.username, createdAdmin.initialPassword)
      expect(loginResp.status()).toBe(200)
      await expect(page).toHaveURL(/\/change-password$/)

      await page.getByPlaceholder('请输入当前密码').fill(createdAdmin.initialPassword)
      await page.getByPlaceholder('请输入新密码').fill(PLATFORM_ADMIN.newPassword)
      await page.getByPlaceholder('请再次输入新密码').fill(PLATFORM_ADMIN.newPassword)
      await page.getByRole('button', { name: '确认修改密码' }).click()
      await expect(page).toHaveURL(/\/platform\/admins(?:\?.*)?$/)

      // 2. 进入 /platform/plans 新建启用套餐
      await createPlanViaUi(page, PLAN_BASIC)

      // 3. 进入 /platform/tenants 发起租户 A 开通（新建初始管理员模式）
      await page.getByRole('link', { name: '租户管理' }).click()
      await expect(page).toHaveURL(/\/platform\/tenants(?:\?.*)?$/)
      await expect(page.getByRole('grid', { name: '租户列表' })).toBeVisible()

      tenantAInitialPassword = await startTenantProvisioningWithNewAdmin(page, {
        code: TENANT_A.code,
        name: TENANT_A.name,
        planCode: PLAN_BASIC.code,
        adminUsername: TENANT_A.adminUsername,
        adminDisplayName: TENANT_A.adminDisplayName,
        adminEmail: TENANT_A.adminEmail,
      })

      // 4. 6 步进度抽屉由真实 Procrastinate worker 推进至 6 步全部成功、租户 A 变为「已就绪」
      const progressDrawer = page.getByRole('dialog')
      await expect(progressDrawer.getByText('已完成 6 / 6 步')).toBeVisible({ timeout: 30_000 })
      await expect(progressDrawer.getByText('已就绪', { exact: true })).toBeVisible({ timeout: 10_000 })
      await expect(
        progressDrawer.locator('ol[aria-label="6 步开通进度列表"] li[data-step-status="succeeded"]'),
      ).toHaveCount(6)

      await progressDrawer.getByRole('button', { name: '关闭', exact: true }).click()
      await expect(progressDrawer).toBeHidden()

      const tenantsTable = page.getByRole('grid', { name: '租户列表' })
      const tenantARow = tenantsTable.getByRole('row').filter({ hasText: TENANT_A.code })
      await expect(tenantARow).toBeVisible()
      await expect(tenantARow).toContainText(TENANT_A.name)
      await expect(tenantARow).toContainText(PLAN_BASIC.name)
      await expect(tenantARow).toContainText('已就绪')
      await expect(tenantARow).toContainText('第 6 步 / 共 6 步')

      // 核验 worker 诊断日志已落盘且不含明文一次性密码
      const workerLogPath = fullstack.workerLogPath
      expect(workerLogPath && existsSync(workerLogPath)).toBe(true)
      if (workerLogPath) {
        const workerLogContent = readFileSync(workerLogPath, 'utf8')
        expect(workerLogContent).not.toContain(tenantAInitialPassword)
      }

      expect(pageErrors).toEqual([])
    } finally {
      await context.close()
    }
  })

  test('场景 2：故障隔离 + 失败续跑（预置同名非空冲突库 → B 第 1 步失败且 A 保持已就绪 → 删除冲突库后续跑 → B 就绪）', async ({
    browser,
    fullstack,
  }) => {
    await fullstack.createConflictTenantDatabase(TENANT_B.code)
    let conflictDropped = false

    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await context.newPage()
      const pageErrors = trackPageErrors(page)

      await loginAsPlatformAdmin(page)
      await page.getByRole('link', { name: '租户管理' }).click()
      await expect(page).toHaveURL(/\/platform\/tenants(?:\?.*)?$/)

      await startTenantProvisioningWithNewAdmin(page, {
        code: TENANT_B.code,
        name: TENANT_B.name,
        planCode: PLAN_BASIC.code,
        adminUsername: TENANT_B.adminUsername,
        adminDisplayName: TENANT_B.adminDisplayName,
        adminEmail: TENANT_B.adminEmail,
      })

      // 1. 真实 worker 执行第 1 步命中同名冲突库而失败，进度抽屉展示中文原因
      const progressDrawer = page.getByRole('dialog')
      const step1Item = progressDrawer.locator('li[data-step-key="create_database"]')
      await expect(step1Item).toHaveAttribute('data-step-status', 'failed', { timeout: 30_000 })
      await expect(progressDrawer.getByText('开通失败', { exact: true })).toBeVisible()
      await expect(step1Item).toContainText('数据库已存在且不属于该租户')
      await expect(progressDrawer.getByRole('button', { name: '续跑' })).toBeVisible()

      // 2. 故障隔离断言：租户 A 仍保持「已就绪」且不受租户 B 开通失败任何影响
      await progressDrawer.getByRole('button', { name: '关闭', exact: true }).click()
      await expect(progressDrawer).toBeHidden()

      const tenantsTable = page.getByRole('grid', { name: '租户列表' })
      await page.getByRole('button', { name: '刷新' }).click()
      const tenantARow = tenantsTable.getByRole('row').filter({ hasText: TENANT_A.code })
      const tenantBRow = tenantsTable.getByRole('row').filter({ hasText: TENANT_B.code })
      await expect(tenantARow).toContainText('已就绪')
      await expect(tenantARow).toContainText('第 6 步 / 共 6 步')
      await expect(tenantBRow).toContainText('开通失败')

      // 3. 测试删除预置冲突库，随后在前端点击「续跑」
      await fullstack.dropConflictTenantDatabase(TENANT_B.code)
      conflictDropped = true

      await tenantBRow.getByRole('button', { name: '查看进度' }).click()
      const retryDrawer = page.getByRole('dialog')
      await expect(retryDrawer.getByRole('heading', { name: '租户开通进度' })).toBeVisible()

      const retryRespPromise = page.waitForResponse(
        (res) =>
          /\/api\/v1\/platform\/tenants\/[^/]+\/provisioning\/retry$/.test(res.url()) &&
          res.request().method() === 'POST',
      )
      await retryDrawer.getByRole('button', { name: '续跑' }).click()
      expect((await retryRespPromise).status()).toBe(202)

      // 4. 真实 worker 续跑走完 6 步，B 变为「已就绪」且第 1 步执行次数递增至 2 次
      await expect(retryDrawer.getByText('已完成 6 / 6 步')).toBeVisible({ timeout: 30_000 })
      await expect(retryDrawer.getByText('已就绪', { exact: true })).toBeVisible({ timeout: 10_000 })
      await expect(
        retryDrawer.locator('ol[aria-label="6 步开通进度列表"] li[data-step-status="succeeded"]'),
      ).toHaveCount(6)
      await expect(retryDrawer.locator('li[data-step-key="create_database"]')).toContainText('执行次数：2 次')

      await retryDrawer.getByRole('button', { name: '关闭', exact: true }).click()
      await expect(tenantARow).toContainText('已就绪')
      await expect(tenantBRow).toContainText('已就绪')
      await expect(tenantBRow).toContainText('第 6 步 / 共 6 步')

      expect(pageErrors).toEqual([])
    } finally {
      await context.close()
      if (!conflictDropped) {
        await fullstack.dropConflictTenantDatabase(TENANT_B.code)
      }
    }
  })

  test('场景 3：使用场景 1 租户 A 初始管理员账号与一次性密码真实登录，被自动带往 /change-password 强制改密', async ({
    browser,
    fullstack,
  }) => {
    expect(tenantAInitialPassword.length).toBeGreaterThanOrEqual(12)

    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await context.newPage()
      const pageErrors = trackPageErrors(page)

      await page.goto('/login')
      await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()

      const loginResp = await submitLoginForm(page, TENANT_A.adminUsername, tenantAInitialPassword)
      expect(loginResp.status()).toBe(200)
      const loginBody = (await loginResp.json()) as { next_step?: string }
      expect(loginBody.next_step).toBe('password_change')

      // 自动带往 /change-password 强制改密页，并展示初始管理员姓名与用户名
      await expect(page).toHaveURL(/\/change-password$/)
      await expect(page.getByRole('heading', { name: '首次登录修改密码' })).toBeVisible()
      await expect(page.getByText(TENANT_A.adminDisplayName)).toBeVisible()
      await expect(page.getByText(TENANT_A.adminUsername)).toBeVisible()

      // 提交真实改密并验证成功
      await page.getByPlaceholder('请输入当前密码').fill(tenantAInitialPassword)
      await page.getByPlaceholder('请输入新密码').fill(TENANT_A.adminNewPassword)
      await page.getByPlaceholder('请再次输入新密码').fill(TENANT_A.adminNewPassword)

      const changePasswordPromise = page.waitForResponse(
        (res) => res.url().endsWith('/api/v1/session/password') && res.request().method() === 'POST',
      )
      await page.getByRole('button', { name: '确认修改密码' }).click()
      expect((await changePasswordPromise).status()).toBe(200)
      await expect(page).not.toHaveURL(/\/change-password$/)

      expect(pageErrors).toEqual([])
    } finally {
      await context.close()
    }
  })

  test('场景 4：对就绪租户 A 执行停用、启用、改套餐与改到期，列表状态与字段即时更新', async ({
    browser,
    fullstack,
  }) => {
    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await context.newPage()
      const pageErrors = trackPageErrors(page)

      await loginAsPlatformAdmin(page)

      // 先新建第二个启用套餐供「改套餐」切换
      await createPlanViaUi(page, PLAN_PRO)

      await page.getByRole('link', { name: '租户管理' }).click()
      await expect(page).toHaveURL(/\/platform\/tenants(?:\?.*)?$/)

      const tenantsTable = page.getByRole('grid', { name: '租户列表' })
      const tenantARow = tenantsTable.getByRole('row').filter({ hasText: TENANT_A.code })
      await expect(tenantARow).toContainText('已就绪')

      // 1. 停用租户 A
      await tenantARow.getByRole('button', { name: '停用' }).click()
      const disableDialog = page.getByRole('alertdialog')
      await expect(disableDialog).toContainText('确认停用租户')
      const disableRespPromise = page.waitForResponse(
        (res) => /\/api\/v1\/platform\/tenants\/[^/]+\/disable$/.test(res.url()) && res.request().method() === 'POST',
      )
      await disableDialog.getByRole('button', { name: '确认停用' }).click()
      expect((await disableRespPromise).status()).toBe(200)
      await expect(disableDialog).toBeHidden()
      await expect(tenantARow).toContainText('已停用')

      // 2. 启用租户 A
      await tenantARow.getByRole('button', { name: '启用' }).click()
      const enableDialog = page.getByRole('alertdialog')
      await expect(enableDialog).toContainText('确认启用租户')
      const enableRespPromise = page.waitForResponse(
        (res) => /\/api\/v1\/platform\/tenants\/[^/]+\/enable$/.test(res.url()) && res.request().method() === 'POST',
      )
      await enableDialog.getByRole('button', { name: '确认启用' }).click()
      expect((await enableRespPromise).status()).toBe(200)
      await expect(enableDialog).toBeHidden()
      await expect(tenantARow).toContainText('已就绪')

      // 3. 改套餐（基础验收套餐 -> 专业验收套餐）
      await tenantARow.getByRole('button', { name: '改套餐' }).click()
      const planModal = page.getByRole('dialog')
      await expect(planModal.getByRole('heading', { name: '修改绑定套餐' })).toBeVisible()
      await selectHeroUiOption(page, planModal, /目标功能套餐|基础验收套餐/, PLAN_PRO.code)

      const updatePlanRespPromise = page.waitForResponse(
        (res) => /\/api\/v1\/platform\/tenants\/[^/]+\/plan$/.test(res.url()) && res.request().method() === 'PUT',
      )
      await planModal.getByRole('button', { name: '保存' }).click()
      expect((await updatePlanRespPromise).status()).toBe(200)
      await expect(planModal).toBeHidden()
      await expect(tenantARow).toContainText(PLAN_PRO.name)
      await expect(tenantARow).toContainText(PLAN_PRO.code)

      // 4. 改到期（设置未来到期时间并即时更新，刷新页面后仍持久生效）
      await tenantARow.getByRole('button', { name: '改到期' }).click()
      const expiryModal = page.getByRole('dialog')
      await expect(expiryModal.getByRole('heading', { name: '修改到期时间' })).toBeVisible()
      await fillProDateTimePicker(expiryModal.locator('[data-incomplete]'), '2028-06-15T18:30')

      const updateExpiryRespPromise = page.waitForResponse(
        (res) => /\/api\/v1\/platform\/tenants\/[^/]+\/expiry$/.test(res.url()) && res.request().method() === 'PUT',
      )
      await expiryModal.getByRole('button', { name: '保存' }).click()
      expect((await updateExpiryRespPromise).status()).toBe(200)
      await expect(expiryModal).toBeHidden()
      await expect(tenantARow).toContainText('2028-06-15')
      await expect(tenantARow).not.toContainText('不到期')

      expect(pageErrors).toEqual([])
    } finally {
      await context.close()
    }
  })

  test('场景 5：开通租户 C（已建库且第 4 步新建平台账号后第 5 步失败）→ 放弃开通二次确认 → C 消失、物理库彻底删除、新建平台账号保留', async ({
    browser,
    fullstack,
  }) => {
    await fullstack.installStep5FailureTrigger(TENANT_C.code)

    const context = await openFreshContext(browser, fullstack.baseURL)
    try {
      const page = await context.newPage()
      const pageErrors = trackPageErrors(page)

      await loginAsPlatformAdmin(page)
      await page.getByRole('link', { name: '租户管理' }).click()
      await expect(page).toHaveURL(/\/platform\/tenants(?:\?.*)?$/)

      await startTenantProvisioningWithNewAdmin(page, {
        code: TENANT_C.code,
        name: TENANT_C.name,
        planCode: PLAN_BASIC.code,
        adminUsername: TENANT_C.adminUsername,
        adminDisplayName: TENANT_C.adminDisplayName,
        adminEmail: TENANT_C.adminEmail,
      })

      // 1. 等待真实 worker 完成第 1–4 步（已建物理库 + 已创建新平台账号）并在第 5 步失败
      const progressDrawer = page.getByRole('dialog')
      await expect(progressDrawer.locator('li[data-step-key="membership"]')).toHaveAttribute(
        'data-step-status',
        'failed',
        { timeout: 30_000 },
      )
      await expect(progressDrawer.getByText('已完成 4 / 6 步')).toBeVisible()
      await expect(progressDrawer.getByText('开通失败', { exact: true })).toBeVisible()

      await fullstack.removeStep5FailureTrigger()

      // 2. 放弃前直连 PostgreSQL 18 确认：租户 C 物理库已存在且带正确身份标记，新建平台账号已存在
      const beforeDb = await fullstack.inspectTenantDatabase(TENANT_C.code)
      expect(beforeDb.exists).toBe(true)
      expect(beforeDb.comment).toMatch(/^zghmvp-tenant:/)

      const beforeAccount = await fullstack.inspectPlatformAccount(TENANT_C.adminUsername)
      expect(beforeAccount.exists).toBe(true)
      expect(beforeAccount.status).toBe('active')

      // 3. 点击「放弃开通」并二次确认
      await progressDrawer.getByRole('button', { name: '放弃开通' }).click()
      const confirmDialog = page.getByRole('alertdialog')
      await expect(confirmDialog).toContainText('确认放弃开通租户')
      await expect(confirmDialog).toContainText('将删除该租户的数据库并清除登记，不可恢复')

      const abandonRespPromise = page.waitForResponse(
        (res) =>
          /\/api\/v1\/platform\/tenants\/[^/]+\/provisioning\/abandon$/.test(res.url()) &&
          res.request().method() === 'POST',
      )
      await confirmDialog.getByRole('button', { name: '确认放弃开通' }).click()
      expect((await abandonRespPromise).status()).toBe(204)

      await expect(confirmDialog).toBeHidden()
      await expect(progressDrawer).toBeHidden()

      // 4. 租户 C 从列表消失，A 与 B 仍正常处于已就绪状态
      const tenantsTable = page.getByRole('grid', { name: '租户列表' })
      await expect(tenantsTable.getByRole('row').filter({ hasText: TENANT_C.code })).toHaveCount(0)
      await expect(tenantsTable.getByRole('row').filter({ hasText: TENANT_A.code })).toContainText('已就绪')
      await expect(tenantsTable.getByRole('row').filter({ hasText: TENANT_B.code })).toContainText('已就绪')

      // 5. 放弃后直连 PostgreSQL 18 确认：租户 C 的物理库已被彻底删除，且新建的平台账号被完整保留
      const afterDb = await fullstack.inspectTenantDatabase(TENANT_C.code)
      expect(afterDb.exists).toBe(false)

      const afterAccount = await fullstack.inspectPlatformAccount(TENANT_C.adminUsername)
      expect(afterAccount.exists).toBe(true)
      expect(afterAccount.accountId).toBe(beforeAccount.accountId)
      expect(afterAccount.status).toBe('active')

      expect(pageErrors).toEqual([])
    } finally {
      await fullstack.removeStep5FailureTrigger()
      await context.close()
    }
  })
})
