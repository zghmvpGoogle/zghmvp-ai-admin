import { randomBytes } from 'node:crypto'

import { expect, test as base, type Browser, type BrowserContext, type Page } from '@playwright/test'

import { startFullstackEnv, type FullstackEnv } from './support/fullstack-harness'

interface WorkerFixtures {
  fullstack: FullstackEnv
}

const test = base.extend<object, WorkerFixtures>({
  fullstack: [
    // eslint-disable-next-line no-empty-pattern
    async ({}, provide) => {
      const env = await startFullstackEnv({
        dbPrefix: 'zghmvp_e2e_layout',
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
const TENANT_ALPHA_CODE = `e2e_ly_a_${RUN_TAG}`
const TENANT_BETA_CODE = `e2e_ly_b_${RUN_TAG}`

const PLATFORM_ADMIN_PASSWORD = `PlatLayout!2026#${RUN_TAG}`

interface ViewportCase {
  readonly label: string
  readonly width: number
  readonly height: number
  readonly openAiSidebar?: boolean
}

const VIEWPORTS: readonly ViewportCase[] = [
  { label: '1440x900', width: 1440, height: 900 },
  { label: '1280x800+AI', width: 1280, height: 800, openAiSidebar: true },
  { label: '1024x768', width: 1024, height: 768 },
  { label: '768x900', width: 768, height: 900 },
]

const MODAL_VIEWPORTS: readonly ViewportCase[] = [
  { label: '1440x900', width: 1440, height: 900 },
  { label: '1280x800', width: 1280, height: 800 },
  { label: '1024x768', width: 1024, height: 768 },
  { label: '768x900', width: 768, height: 900 },
]

const PLATFORM_ROUTES: readonly string[] = [
  '/platform/tenants',
  '/platform/plans',
  '/platform/admins',
  '/platform/accounts',
  '/platform/approvals',
  '/platform/announcements',
  '/platform/announcements/new',
  '/platform/ai-providers',
  '/platform/settings',
  '/platform/audit',
  '/platform/messages',
  '/platform/tasks',
  '/platform/profile',
  '/platform/support-access',
]

const TENANT_ROUTES: readonly string[] = [
  '/system/users',
  '/system/departments',
  '/system/roles',
  '/system/groups',
  '/system/temporary-grants',
  '/system/sod-rules',
  '/system/permission-templates',
  '/system/permission-holders',
  '/system/approvals',
  '/system/announcements',
  '/system/announcements/new',
  '/system/support-access',
  '/system/dictionaries',
  '/system/settings',
  '/system/ai-settings',
  '/system/files',
  '/system/audit',
  '/messages',
  '/tasks',
  '/profile',
  '/me/delegations',
]

async function createContext(browser: Browser, baseURL: string): Promise<BrowserContext> {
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

  await expect(page).toHaveURL(/\/change-password$/, { timeout: 15_000 })
  await page.getByPlaceholder('请输入当前密码').fill(input.initialPassword)
  await page.getByPlaceholder('请输入新密码').fill(input.newPassword)
  await page.getByPlaceholder('请再次输入新密码').fill(input.newPassword)
  await page.getByRole('button', { name: '确认修改密码' }).click()
  await expect(page).not.toHaveURL(/\/change-password$/, { timeout: 15_000 })
}

async function waitForPageSettled(page: Page): Promise<void> {
  await page.waitForLoadState('domcontentloaded')
  // 等待首屏异步数据与动画稳定，避免在加载中采样几何尺寸
  await page.waitForTimeout(160)
}

interface LayoutGeometryReport {
  readonly scrollWidth: number
  readonly innerWidth: number
  readonly headerOverflow: string | null
  readonly headerOverlap: string | null
  readonly crushedButtons: readonly string[]
  readonly clippedControls: readonly string[]
}

async function inspectPageLayoutGeometry(page: Page): Promise<LayoutGeometryReport> {
  return page.evaluate(() => {
    const innerWidth = window.innerWidth
    const scrollWidth = document.documentElement.scrollWidth

    let headerOverflow: string | null = null
    let headerOverlap: string | null = null
    const header = document.querySelector('header')
    if (header) {
      const hRect = header.getBoundingClientRect()
      if (header.scrollWidth > header.clientWidth + 1 || hRect.right > innerWidth + 1) {
        headerOverflow = `header scrollWidth=${String(header.scrollWidth)}, clientWidth=${String(header.clientWidth)}, right=${String(Math.round(hRect.right))}, innerWidth=${String(innerWidth)}`
      }
      const children = Array.from(header.children).filter((el) => {
        const style = window.getComputedStyle(el)
        return style.display !== 'none' && style.visibility !== 'hidden'
      })
      if (children.length >= 2) {
        const leftRect = children[0].getBoundingClientRect()
        const rightRect = children[children.length - 1].getBoundingClientRect()
        if (leftRect.width > 0 && rightRect.width > 0 && leftRect.right > rightRect.left + 1) {
          headerOverlap = `header children overlap: left.right=${String(Math.round(leftRect.right))} > right.left=${String(Math.round(rightRect.left))}`
        }
      }
    }

    const crushedButtons: string[] = []
    const clippedControls: string[] = []

    const buttons = Array.from(document.querySelectorAll('button, [role="tab"]'))
    for (const btn of buttons) {
      const style = window.getComputedStyle(btn)
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
        continue
      }
      const rect = btn.getBoundingClientRect()
      if (rect.width === 0 || rect.height === 0) {
        continue
      }
      const text = btn.textContent.replace(/\s+/g, ' ').trim()

      // 忽略卡片式大按钮（如租户选择卡片、树形行按钮、多行富卡片按钮）
      const isCardButton =
        btn.className.includes('flex-col') ||
        btn.className.includes('p-4') ||
        btn.closest('[data-testid^="tenant-card-"]') !== null ||
        btn.closest('[role="treeitem"]') !== null

      if (!isCardButton && text.length >= 2 && rect.height > 44 && rect.width < 110) {
        crushedButtons.push(
          `"${text.slice(0, 24)}" (${String(Math.round(rect.width))}x${String(Math.round(rect.height))})`,
        )
      }

      // 跳过表格内部横向滚动容器与侧边悬浮抽屉，仅检测主壳体与页面级按钮是否裁切出视口右侧
      const insideTableScroll = btn.closest('table') !== null || btn.closest('[role="grid"]') !== null
      const insideFixedOverlay = btn.closest('[data-testid="ai-assistant-sidebar"]') !== null
      if (!insideTableScroll && !insideFixedOverlay && rect.right > innerWidth + 2) {
        clippedControls.push(
          `"${text.slice(0, 24) || btn.getAttribute('aria-label') || 'button'}" right=${String(Math.round(rect.right))} > ${String(innerWidth)}`,
        )
      }
    }

    return {
      scrollWidth,
      innerWidth,
      headerOverflow,
      headerOverlap,
      crushedButtons,
      clippedControls,
    }
  })
}

async function assertCleanLayout(page: Page, routeLabel: string, viewportLabel: string): Promise<void> {
  const report = await inspectPageLayoutGeometry(page)
  const ctx = `[${routeLabel} @ ${viewportLabel}]`
  expect(report.scrollWidth, `${ctx} 页面存在水平溢出`).toBeLessThanOrEqual(report.innerWidth + 1)
  expect(report.headerOverflow, `${ctx} 顶栏发生溢出`).toBeNull()
  expect(report.headerOverlap, `${ctx} 顶栏左右元素重叠`).toBeNull()
  expect(report.crushedButtons, `${ctx} 存在被挤压竖排换行的按钮`).toEqual([])
  expect(report.clippedControls, `${ctx} 存在超出视口右边界被裁切的控件`).toEqual([])
}

async function assertDialogCenteredAndBounded(page: Page, dialogLabel: string, viewport: ViewportCase): Promise<void> {
  const dialogs = page.locator('[role="dialog"], [role="alertdialog"]')
  const count = await dialogs.count()
  expect(count, `[${dialogLabel} @ ${viewport.label}] 弹窗未渲染`).toBeGreaterThan(0)

  const dialog = dialogs.last()
  await expect(dialog, `[${dialogLabel} @ ${viewport.label}] 弹窗应可见`).toBeVisible({ timeout: 10_000 })
  // 等待 HeroUI 弹窗入场缩放动画完成（250ms）后再读取精确边界框
  await page.waitForTimeout(300)

  const box = await dialog.boundingBox()
  expect(box, `[${dialogLabel} @ ${viewport.label}] 无法获取弹窗 boundingBox`).not.toBeNull()
  if (!box) return

  const ctx = `[${dialogLabel} @ ${viewport.label}] box=(x=${String(Math.round(box.x))}, y=${String(Math.round(box.y))}, w=${String(Math.round(box.width))}, h=${String(Math.round(box.height))})`
  const centerX = box.x + box.width / 2
  const centerY = box.y + box.height / 2

  expect(Math.abs(centerX - viewport.width / 2), `${ctx} 未水平居中`).toBeLessThanOrEqual(12)
  expect(Math.abs(centerY - viewport.height / 2), `${ctx} 未垂直居中`).toBeLessThanOrEqual(24)
  expect(box.y, `${ctx} 顶边距不足 16px（疑似贴顶或全高抽屉）`).toBeGreaterThanOrEqual(16)
  expect(box.y + box.height, `${ctx} 底边距不足 16px（疑似贴底或全高抽屉）`).toBeLessThanOrEqual(viewport.height - 16)
  expect(box.height, `${ctx} 高度超过视口 90%（严禁 100vh 全高抽屉）`).toBeLessThanOrEqual(viewport.height * 0.9)
  expect(box.width, `${ctx} 宽度过窄（疑似侧边窄条弹窗）`).toBeGreaterThanOrEqual(Math.min(420, viewport.width - 40))
  expect(box.width, `${ctx} 宽度超出视口边距`).toBeLessThanOrEqual(viewport.width - 32)
}

async function closeTopDialog(page: Page): Promise<void> {
  const dialogs = page.locator('[role="dialog"], [role="alertdialog"]')
  const before = await dialogs.count()
  if (before === 0) return

  const topDialog = dialogs.last()
  const closeBtn = topDialog.getByRole('button', { name: /关闭|取消/ }).first()
  if (await closeBtn.isVisible().catch(() => false)) {
    await closeBtn.click()
  } else {
    await page.keyboard.press('Escape')
  }
  await expect(dialogs).toHaveCount(before - 1, { timeout: 10_000 })
}

test.describe('全站居中弹窗与多视口响应式布局回归', () => {
  test.describe.configure({ mode: 'serial' })

  let seeded = false
  let adminUsername = ''

  test('1. 公共页面与全站 14 个平台管理路由在 4 档视口下零溢出、零挤压、零报错', async ({ browser, fullstack }) => {
    test.setTimeout(180_000)

    const seed = await fullstack.seedSlice3aGoldenSample({
      alphaCode: TENANT_ALPHA_CODE,
      betaCode: TENANT_BETA_CODE,
    })
    seeded = true
    adminUsername = seed.adminUsername
    const platformInitialPassword = seed.initialPasswords[seed.adminUsername]
    expect(platformInitialPassword, '缺少平台管理员初始密码').toBeTruthy()

    const ctx = await createContext(browser, fullstack.baseURL)
    const page = await ctx.newPage()
    const runtimeErrors: string[] = []
    page.on('pageerror', (err) => {
      runtimeErrors.push(`pageerror: ${err.message}`)
    })

    try {
      // 1) 公共登录页多视口检查
      await page.goto('/login')
      await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
      for (const vp of MODAL_VIEWPORTS) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await waitForPageSettled(page)
        await assertCleanLayout(page, '/login', vp.label)
      }

      // 2) 平台管理员登录并检查 /select-tenant
      await page.setViewportSize({ width: 1440, height: 900 })
      await loginAndCompleteFirstPasswordChange(page, {
        username: seed.adminUsername,
        initialPassword: platformInitialPassword,
        newPassword: PLATFORM_ADMIN_PASSWORD,
      })

      await expect(page).toHaveURL(/\/select-tenant$/)
      for (const vp of MODAL_VIEWPORTS) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await waitForPageSettled(page)
        await assertCleanLayout(page, '/select-tenant', vp.label)
      }

      // 3) 进入平台工作区并遍历全部 14 个平台管理路由
      await page.setViewportSize({ width: 1440, height: 900 })
      await page.getByRole('button', { name: /进入平台管理/ }).click()
      await expect(page).toHaveURL(/\/platform\//, { timeout: 15_000 })

      for (const route of PLATFORM_ROUTES) {
        await page.goto(route)
        await waitForPageSettled(page)
        for (const vp of MODAL_VIEWPORTS) {
          await page.setViewportSize({ width: vp.width, height: vp.height })
          await page.waitForTimeout(120)
          await assertCleanLayout(page, route, vp.label)
        }
      }

      // 4) 验证平台核心弹窗（开通租户、新建套餐、新增平台模型）在 4 档视口下均严格居中且受限高保护
      await page.goto('/platform/tenants')
      await waitForPageSettled(page)
      for (const vp of MODAL_VIEWPORTS) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await page.getByRole('button', { name: '开通租户' }).click()
        await assertDialogCenteredAndBounded(page, '开通租户弹窗', vp)
        await closeTopDialog(page)
      }

      await page.goto('/platform/plans')
      await waitForPageSettled(page)
      for (const vp of MODAL_VIEWPORTS) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await page.getByRole('button', { name: '新建套餐' }).first().click()
        await assertDialogCenteredAndBounded(page, '新建套餐弹窗', vp)
        await closeTopDialog(page)
      }

      await page.goto('/platform/ai-providers')
      await waitForPageSettled(page)
      const addModelBtn = page.getByRole('button', { name: '新增模型' })
      if (await addModelBtn.isVisible().catch(() => false)) {
        for (const vp of MODAL_VIEWPORTS) {
          await page.setViewportSize({ width: vp.width, height: vp.height })
          await addModelBtn.click()
          await assertDialogCenteredAndBounded(page, '新增平台模型弹窗', vp)
          await closeTopDialog(page)
        }
      }

      expect(runtimeErrors, '平台侧存在未捕获运行时异常').toEqual([])
    } finally {
      await ctx.close()
    }
  })

  test('2. 租户工作区 21 个路由在 4 档视口（含 1280+AI 侧栏）零溢出且核心前抽屉/弹窗全部居中', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(240_000)
    expect(seeded).toBe(true)

    const ctx = await createContext(browser, fullstack.baseURL)
    const page = await ctx.newPage()
    const runtimeErrors: string[] = []
    page.on('pageerror', (err) => {
      runtimeErrors.push(`pageerror: ${err.message}`)
    })

    try {
      // 使用初始租户管理员（s3a_e2e_admin，持有全套租户权限与 AI 助手权限）进入 Alpha 租户工作区
      await page.goto('/login')
      await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
      await page.getByPlaceholder('请输入用户名或邮箱').fill(adminUsername)
      await page.getByPlaceholder('请输入密码').fill(PLATFORM_ADMIN_PASSWORD)
      await page.getByRole('button', { name: '登录' }).click()
      await expect(page).toHaveURL(/\/select-tenant$/, { timeout: 15_000 })
      await page.getByTestId(`tenant-card-${TENANT_ALPHA_CODE}`).click()
      await expect(page.getByTestId('tenant-header-name')).toBeVisible({ timeout: 15_000 })

      // 1) 遍历全部 21 个租户路由 × 4 档视口（含 1280×800 打开 328px AI 侧栏）
      const aiToggle = page.getByTestId('ai-assistant-toggle-btn')
      const hasAiToggle = await aiToggle.isVisible().catch(() => false)

      for (const route of TENANT_ROUTES) {
        await page.goto(route)
        await waitForPageSettled(page)
        await expect(
          page.getByRole('region', { name: '无权限访问' }),
          `租户管理员访问 ${route} 不应落入无权限兜底页`,
        ).toHaveCount(0)

        for (const vp of VIEWPORTS) {
          await page.setViewportSize({ width: vp.width, height: vp.height })

          if (hasAiToggle) {
            const aiSidebar = page.getByTestId('ai-assistant-sidebar')
            const isOpen = await aiSidebar.isVisible().catch(() => false)
            if (vp.openAiSidebar && !isOpen) {
              await aiToggle.click()
              await expect(aiSidebar).toBeVisible()
            } else if (!vp.openAiSidebar && isOpen) {
              await page.getByTestId('ai-sidebar-close-btn').click()
              await expect(aiSidebar).toBeHidden()
            }
          }

          await page.waitForTimeout(120)
          await assertCleanLayout(page, route, vp.label)
        }
      }

      // 确保检查弹窗前关闭 AI 侧栏，免于遮挡低视口
      const aiClose = page.getByTestId('ai-sidebar-close-btn')
      if (await aiClose.isVisible().catch(() => false)) {
        await aiClose.click()
      }

      // 2) 验证租户核心弹窗与全部原 Drawer 改造后的居中弹窗几何形态
      // 2a. 用户管理：新建员工、员工详情、有效权限溯源、导出弹窗
      await page.goto('/system/users')
      await waitForPageSettled(page)
      for (const vp of MODAL_VIEWPORTS) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await page.getByRole('button', { name: '新建员工' }).click()
        await assertDialogCenteredAndBounded(page, '新建员工弹窗', vp)
        await closeTopDialog(page)
      }

      await page.setViewportSize({ width: 1440, height: 900 })
      const detailBtn = page.getByRole('button', { name: '详情' }).first()
      await expect(detailBtn).toBeVisible({ timeout: 10_000 })
      for (const vp of MODAL_VIEWPORTS) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await detailBtn.click()
        await assertDialogCenteredAndBounded(page, '员工详情弹窗', vp)
        await closeTopDialog(page)
      }

      const effectiveBtn = page.getByRole('button', { name: '有效权限' }).first()
      if (await effectiveBtn.isVisible().catch(() => false)) {
        await page.setViewportSize({ width: 1280, height: 800 })
        await effectiveBtn.click()
        await assertDialogCenteredAndBounded(page, '有效权限溯源弹窗', MODAL_VIEWPORTS[1])
        await closeTopDialog(page)
      }

      const exportBtn = page.getByRole('button', { name: '导出' }).first()
      if (await exportBtn.isVisible().catch(() => false)) {
        await page.setViewportSize({ width: 1024, height: 768 })
        await exportBtn.click()
        await assertDialogCenteredAndBounded(page, '员工导出弹窗', MODAL_VIEWPORTS[2])
        await closeTopDialog(page)
      }

      // 2b. 角色管理：新建角色（xl 权限矩阵居中弹窗）
      await page.goto('/system/roles')
      await waitForPageSettled(page)
      for (const vp of [MODAL_VIEWPORTS[0], MODAL_VIEWPORTS[3]]) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await page.getByRole('button', { name: '新建角色' }).click()
        await assertDialogCenteredAndBounded(page, '新建角色弹窗', vp)
        await closeTopDialog(page)
      }

      // 2c. 部门管理：新增子部门
      await page.goto('/system/departments')
      await waitForPageSettled(page)
      await page.setViewportSize({ width: 1024, height: 768 })
      await page.getByRole('button', { name: '新增子部门' }).click()
      await assertDialogCenteredAndBounded(page, '新增子部门弹窗', MODAL_VIEWPORTS[2])
      await closeTopDialog(page)

      // 2d. 用户组管理：新建用户组
      await page.goto('/system/groups')
      await waitForPageSettled(page)
      await page.setViewportSize({ width: 1280, height: 800 })
      await page.getByRole('button', { name: '新建用户组' }).click()
      await assertDialogCenteredAndBounded(page, '新建用户组弹窗', MODAL_VIEWPORTS[1])
      await closeTopDialog(page)

      // 2e. 数据字典：新建类型
      await page.goto('/system/dictionaries')
      await waitForPageSettled(page)
      await page.setViewportSize({ width: 768, height: 900 })
      await page.getByRole('button', { name: '新建类型' }).click()
      await assertDialogCenteredAndBounded(page, '新建字典类型弹窗', MODAL_VIEWPORTS[3])
      await closeTopDialog(page)

      // 2f. 排障授权：发起排障授权
      await page.goto('/system/support-access')
      await waitForPageSettled(page)
      await page.setViewportSize({ width: 1280, height: 800 })
      await page.getByRole('button', { name: '发起排障授权' }).click()
      await assertDialogCenteredAndBounded(page, '发起排障授权弹窗', MODAL_VIEWPORTS[1])
      await closeTopDialog(page)

      // 2g. 高危审批：申请全量导出
      await page.goto('/system/approvals')
      await waitForPageSettled(page)
      const createApprovalBtn = page.getByRole('button', { name: '申请全量导出' })
      if (await createApprovalBtn.isVisible().catch(() => false)) {
        await page.setViewportSize({ width: 1024, height: 768 })
        await createApprovalBtn.click()
        await assertDialogCenteredAndBounded(page, '高危审批申请弹窗', MODAL_VIEWPORTS[2])
        await closeTopDialog(page)
      }

      // 2h. 个人中心：编辑资料 & 修改密码（并验证暗色模式下弹窗同样居中无异常）
      await page.goto('/profile')
      await waitForPageSettled(page)
      await page.setViewportSize({ width: 768, height: 900 })
      await page.getByRole('button', { name: '编辑资料' }).click()
      await assertDialogCenteredAndBounded(page, '编辑资料弹窗', MODAL_VIEWPORTS[3])
      await closeTopDialog(page)

      // 切换至暗色模式验证编辑资料与修改密码弹窗
      await page.getByRole('button', { name: /切换至暗色模式/ }).click()
      await page.getByRole('button', { name: '修改密码' }).click()
      await assertDialogCenteredAndBounded(page, '修改密码弹窗（暗色）', MODAL_VIEWPORTS[3])
      await closeTopDialog(page)

      expect(runtimeErrors, '租户侧存在未捕获运行时异常').toEqual([])
    } finally {
      await ctx.close()
    }
  })
})
