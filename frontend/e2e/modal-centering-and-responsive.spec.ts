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

const PHONE = { label: '390x844', width: 390, height: 844 }

const VIEWPORTS: readonly ViewportCase[] = [
  { label: '1440x900', width: 1440, height: 900 },
  { label: '1280x800+AI', width: 1280, height: 800, openAiSidebar: true },
  { label: '1024x768', width: 1024, height: 768 },
  { label: '768x900', width: 768, height: 900 },
  PHONE,
]

const MODAL_VIEWPORTS: readonly ViewportCase[] = [
  { label: '1440x900', width: 1440, height: 900 },
  { label: '1280x800', width: 1280, height: 800 },
  { label: '1024x768', width: 1024, height: 768 },
  { label: '768x900', width: 768, height: 900 },
  PHONE,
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
  '/platform/ops',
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
  '/system/access-reviews',
  '/system/approvals',
  '/system/announcements',
  '/system/announcements/new',
  '/system/support-access',
  '/system/dictionaries',
  '/system/service-accounts',
  '/system/settings',
  '/system/ai-settings',
  '/system/files',
  '/analysis/datasets',
  '/analysis/data-sources',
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

async function waitForPageSettled(page: Page, options?: { expectRows?: boolean }): Promise<void> {
  await page.waitForLoadState('domcontentloaded')
  // 等待懒加载路由分片与首屏异步加载遮罩/骨架消失后再采样几何尺寸，避免提前跳过表格校验
  const routePending = page.getByTestId('route-pending-fallback')
  await routePending.waitFor({ state: 'hidden', timeout: 15_000 }).catch(() => undefined)
  for (let round = 0; round < 2; round += 1) {
    const loadingText = page.getByText(/正在加载/).first()
    if (await loadingText.isVisible().catch(() => false)) {
      await loadingText.waitFor({ state: 'hidden', timeout: 15_000 }).catch(() => undefined)
    }
    await page.waitForTimeout(160)
  }
  if (options?.expectRows) {
    await page
      .locator('table tbody tr')
      .first()
      .waitFor({ state: 'visible', timeout: 15_000 })
      .catch(() => undefined)
  }
}

interface TableActionsAuditReport {
  readonly tablesWithActionColumn: number
  readonly tablesWithDataRows: number
  readonly stickyOverflowVerified: number
  readonly violations: readonly string[]
}

async function inspectAndAssertTableActions(
  page: Page,
  routeLabel: string,
  viewportLabel: string,
  options?: { expectRows?: boolean; expectStickyOverflow?: boolean },
): Promise<TableActionsAuditReport> {
  const report = await page.evaluate(async () => {
    const waitFrames = async () => {
      await new Promise<void>((resolve) => {
        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            resolve()
          })
        })
      })
    }

    const isOpaqueColor = (colorStr: string): boolean => {
      const normalized = colorStr.trim().toLowerCase()
      if (!normalized || normalized === 'transparent') {
        return false
      }
      // rgba(r, g, b, a)
      const rgbaMatch = /^rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*([\d.]+)\s*\)$/.exec(normalized)
      if (rgbaMatch) {
        return Number.parseFloat(rgbaMatch[1]) >= 0.99
      }
      // rgb(r, g, b) or rgb(r g b / a) or oklch(... / a) or color(... / a)
      const slashMatch = /\/\s*([\d.]+)(%?)\s*\)$/.exec(normalized)
      if (slashMatch) {
        const raw = Number.parseFloat(slashMatch[1])
        const alpha = slashMatch[2] === '%' ? raw / 100 : raw
        return alpha >= 0.99
      }
      return true
    }

    const tables = Array.from(document.querySelectorAll('table'))
    let tablesWithActionColumn = 0
    let tablesWithDataRows = 0
    let stickyOverflowVerified = 0
    const violations: string[] = []

    for (const [tableIdx, tableEl] of tables.entries()) {
      const tableStyle = window.getComputedStyle(tableEl)
      if (tableStyle.display === 'none' || tableStyle.visibility === 'hidden') {
        continue
      }
      const tableRect = tableEl.getBoundingClientRect()
      if (tableRect.width === 0 || tableRect.height === 0) {
        continue
      }

      const headerRow = tableEl.querySelector('thead tr')
      if (!headerRow) {
        continue
      }
      const headerCells = Array.from(headerRow.children).filter(
        (el): el is HTMLTableCellElement => el.tagName === 'TH' || el.tagName === 'TD',
      )
      const actionColIdx = headerCells.findIndex((cell) => cell.textContent.trim() === '操作')
      if (actionColIdx === -1) {
        continue
      }
      tablesWithActionColumn += 1

      const actionTh = headerCells[actionColIdx]
      const tbody = tableEl.querySelector('tbody')
      if (!tbody) {
        continue
      }
      const bodyRows = Array.from(tbody.children).filter((tr): tr is HTMLTableRowElement => {
        if (tr.tagName !== 'TR') return false
        if (tr.getAttribute('role') === 'presentation') return false
        const cells = Array.from(tr.children)
        if (cells.length <= 1 && cells[0]?.getAttribute('colspan')) return false
        return cells.length > actionColIdx
      })
      if (bodyRows.length === 0) {
        continue
      }
      tablesWithDataRows += 1

      const tableTag = `table#${String(tableIdx)}(${tableEl.getAttribute('aria-label') || 'unnamed'})`

      // 1) 单行操作按钮与紧凑表行高度校验
      for (const [rowIdx, tr] of bodyRows.slice(0, 8).entries()) {
        const trRect = tr.getBoundingClientRect()
        const hasExpandedError = tr.querySelector('[data-testid^="task-error-"]') !== null
        if (!hasExpandedError && trRect.height > 76) {
          violations.push(`${tableTag} row#${String(rowIdx)} 高度过大: ${String(Math.round(trRect.height))}px > 76px`)
        }

        const actionTd = tr.children[actionColIdx] as HTMLTableCellElement | undefined
        if (!actionTd) continue
        const tdRect = actionTd.getBoundingClientRect()
        const controls = Array.from(actionTd.querySelectorAll('button, a')).filter((el) => {
          const st = window.getComputedStyle(el)
          const r = el.getBoundingClientRect()
          return st.display !== 'none' && st.visibility !== 'hidden' && r.width > 0 && r.height > 0
        })

        if (controls.length >= 2) {
          const centersY = controls.map((el) => {
            const r = el.getBoundingClientRect()
            return r.top + r.height / 2
          })
          const spreadY = Math.max(...centersY) - Math.min(...centersY)
          if (spreadY > 4) {
            violations.push(
              `${tableTag} row#${String(rowIdx)} 操作按钮发生换行: centerY 偏差 ${String(Math.round(spreadY))}px`,
            )
          }
        }

        for (const ctrl of controls) {
          const btnRect = ctrl.getBoundingClientRect()
          if (btnRect.left < tdRect.left - 1 || btnRect.right > tdRect.right + 1) {
            violations.push(`${tableTag} row#${String(rowIdx)} 操作按钮 "${ctrl.textContent.trim()}" 溢出单元格边界`)
          }
        }
      }

      // 2) sticky 定位与 100% 不透明背景色校验
      const firstBodyRow = bodyRows[0]
      const firstActionTd = firstBodyRow.children[actionColIdx] as HTMLTableCellElement
      const thStyle = window.getComputedStyle(actionTh)
      const tdStyle = window.getComputedStyle(firstActionTd)

      if (thStyle.position !== 'sticky') {
        violations.push(`${tableTag} 操作列表头 position=${thStyle.position}（应为 sticky）`)
      }
      if (tdStyle.position !== 'sticky') {
        violations.push(`${tableTag} 操作列单元格 position=${tdStyle.position}（应为 sticky）`)
      }
      if (!isOpaqueColor(thStyle.backgroundColor)) {
        violations.push(`${tableTag} 操作列表头背景非不透明: ${thStyle.backgroundColor}`)
      }
      if (!isOpaqueColor(tdStyle.backgroundColor)) {
        violations.push(`${tableTag} 操作列单元格背景非不透明: ${tdStyle.backgroundColor}`)
      }

      // 3) 横向滚动容器下的右侧贴边锁定与阴影开关校验
      const scrollWrapper = tableEl.closest<HTMLElement>('[data-table-scroll="true"], [class*="overflow-x-auto"]')
      if (scrollWrapper && scrollWrapper.scrollWidth > scrollWrapper.clientWidth + 4) {
        const hasPingAttr = scrollWrapper.hasAttribute('data-ping-right')
        const firstDataTd = firstBodyRow.children[0] as HTMLTableCellElement
        const maxScroll = Math.max(0, scrollWrapper.scrollWidth - scrollWrapper.clientWidth)

        scrollWrapper.scrollLeft = 0
        await waitFrames()

        const wrapperRect0 = scrollWrapper.getBoundingClientRect()
        const thRect0 = actionTh.getBoundingClientRect()
        const tdRect0 = firstActionTd.getBoundingClientRect()
        const firstDataLeft0 = firstDataTd.getBoundingClientRect().left

        if (Math.abs(thRect0.right - wrapperRect0.right) > 2) {
          violations.push(
            `${tableTag} scrollLeft=0 表头未紧贴右边界: th.right=${String(Math.round(thRect0.right))} vs wrapper.right=${String(Math.round(wrapperRect0.right))}`,
          )
        }
        if (Math.abs(tdRect0.right - wrapperRect0.right) > 2) {
          violations.push(
            `${tableTag} scrollLeft=0 操作格未紧贴右边界: td.right=${String(Math.round(tdRect0.right))} vs wrapper.right=${String(Math.round(wrapperRect0.right))}`,
          )
        }
        if (hasPingAttr && scrollWrapper.getAttribute('data-ping-right') !== 'true') {
          violations.push(`${tableTag} scrollLeft=0 且存在横向溢出时 data-ping-right 应为 true`)
        }

        // 中段滚动校验：数据列左移，操作列稳固贴右
        const midScroll = Math.min(160, Math.max(12, Math.floor(maxScroll / 2)))
        scrollWrapper.scrollLeft = midScroll
        await waitFrames()

        const wrapperRectMid = scrollWrapper.getBoundingClientRect()
        const thRectMid = actionTh.getBoundingClientRect()
        const tdRectMid = firstActionTd.getBoundingClientRect()
        const firstDataLeftMid = firstDataTd.getBoundingClientRect().left

        if (Math.abs(thRectMid.right - wrapperRectMid.right) > 2) {
          violations.push(`${tableTag} scrollLeft=${String(midScroll)} 表头未保持固定右贴边`)
        }
        if (Math.abs(tdRectMid.right - wrapperRectMid.right) > 2) {
          violations.push(`${tableTag} scrollLeft=${String(midScroll)} 操作格未保持固定右贴边`)
        }
        if (firstDataLeftMid >= firstDataLeft0 - 4) {
          violations.push(`${tableTag} 横向滚动未带动首列数据左移`)
        }

        // 滚至最右校验：操作列贴右且右侧阴影关闭
        scrollWrapper.scrollLeft = maxScroll
        await waitFrames()

        const wrapperRectEnd = scrollWrapper.getBoundingClientRect()
        const thRectEnd = actionTh.getBoundingClientRect()
        const tdRectEnd = firstActionTd.getBoundingClientRect()
        if (Math.abs(thRectEnd.right - wrapperRectEnd.right) > 2) {
          violations.push(`${tableTag} scrollLeft=max 表头未保持固定右贴边`)
        }
        if (Math.abs(tdRectEnd.right - wrapperRectEnd.right) > 2) {
          violations.push(`${tableTag} scrollLeft=max 操作格未保持固定右贴边`)
        }
        if (hasPingAttr && scrollWrapper.getAttribute('data-ping-right') !== 'false') {
          violations.push(`${tableTag} scrollLeft=max 时 data-ping-right 应切换为 false`)
        }

        scrollWrapper.scrollLeft = 0
        await waitFrames()
        stickyOverflowVerified += 1
      }
    }

    return {
      tablesWithActionColumn,
      tablesWithDataRows,
      stickyOverflowVerified,
      violations,
    }
  })

  const ctx = `[${routeLabel} @ ${viewportLabel}]`
  expect(report.violations, `${ctx} 表格操作列/紧凑行高/右侧固定校验失败`).toEqual([])
  if (options?.expectRows) {
    expect(report.tablesWithDataRows, `${ctx} 应至少包含 1 个带真实数据行的操作列表格`).toBeGreaterThan(0)
  }
  if (options?.expectStickyOverflow) {
    expect(report.stickyOverflowVerified, `${ctx} 窄视口下应触发并校验横向滚动右侧固定`).toBeGreaterThan(0)
  }
  return report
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
        // 工作区选择页允许换行，只有两个方向都相交才属于遮挡。
        const sameRow = Math.min(leftRect.bottom, rightRect.bottom) > Math.max(leftRect.top, rightRect.top)
        const stacked = location.pathname === '/select-tenant' && !sameRow
        if (!stacked && leftRect.width > 0 && rightRect.width > 0 && leftRect.right > rightRect.left + 1) {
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

      // 跳过表格内部横向滚动容器与单独检查的 AI 助手，检测页面级按钮是否被视口裁切。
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

async function assertWorkspaceLayout(page: Page, route: string, viewport: ViewportCase): Promise<void> {
  // 视口已缩小时，上一帧的桌面侧栏可能仍占宽。等导航切换完成，再按原阈值测量。
  const name = viewport.width < 640 ? '打开导航菜单' : '侧边导航'
  await expect(page.getByRole('button', { name, exact: true })).toBeVisible()
  await assertCleanLayout(page, route, viewport.label)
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
  // 等待弹窗和外层容器实际完成入场缩放，避免高负载时量到动画中的边界。
  await dialog.evaluate(async (element) => {
    for (let current: Element | null = element; current; current = current.parentElement) {
      await Promise.all(current.getAnimations().map((animation) => animation.finished))
    }
  })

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
  let adminPasswordChanged = false

  test('1. 公共页面与全站 15 个平台管理路由在 5 档视口下零溢出、零挤压、零报错', async ({ browser, fullstack }) => {
    test.setTimeout(360_000)

    const seed = await fullstack.seedOrgAuthGoldenSample({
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
      adminPasswordChanged = true

      await expect(page).toHaveURL(/\/select-tenant$/)
      for (const vp of MODAL_VIEWPORTS) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await waitForPageSettled(page)
        await assertCleanLayout(page, '/select-tenant', vp.label)
      }

      // 3) 进入平台工作区并遍历全部 15 个平台管理路由
      await page.setViewportSize({ width: 1440, height: 900 })
      await page.getByRole('button', { name: /进入平台管理/ }).click()
      await expect(page).toHaveURL(/\/platform\//, { timeout: 15_000 })

      const SEEDED_PLATFORM_TABLE_ROUTES = new Set([
        '/platform/tenants',
        '/platform/plans',
        '/platform/admins',
        '/platform/accounts',
        '/platform/audit',
        '/platform/ops',
      ])

      for (const route of PLATFORM_ROUTES) {
        const expectRows = SEEDED_PLATFORM_TABLE_ROUTES.has(route)
        await page.goto(route)
        await waitForPageSettled(page, { expectRows })
        for (const vp of MODAL_VIEWPORTS) {
          await page.setViewportSize({ width: vp.width, height: vp.height })
          await assertWorkspaceLayout(page, route, vp)
          await inspectAndAssertTableActions(page, route, vp.label, {
            expectRows,
            expectStickyOverflow:
              ((route === '/platform/tenants' || route === '/platform/plans') && vp.width <= 1024) ||
              (route === '/platform/ops' && vp.width <= 768),
          })
        }
      }

      await page.goto('/platform/announcements')
      await page.setViewportSize({ width: 768, height: 900 })
      await page.getByRole('button', { name: '侧边导航', expanded: true }).click()
      await expect(page.getByRole('button', { name: '侧边导航', expanded: false })).toBeVisible()
      const keyword = page.getByRole('textbox', { name: '搜索公告标题' })
      await expect(keyword).toBeVisible()
      await expect
        .poll(() =>
          keyword.evaluate((input) => {
            const search = input.closest('form')?.querySelector('button[type="submit"]')
            if (!search) throw new Error('缺少查询按钮')
            const field = input.getBoundingClientRect()
            const button = search.getBoundingClientRect()
            return field.right < button.left || field.bottom < button.top
          }),
        )
        .toBe(true)

      // 4) 验证平台核心弹窗（开通租户、新建套餐、新增平台模型）在 5 档视口下均严格居中且受限高保护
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

      await page.goto('/platform/ops')
      await waitForPageSettled(page)
      const inspectMetricBtn = page.getByRole('button', { name: '查看指标' }).first()
      await expect(inspectMetricBtn).toBeVisible({ timeout: 10_000 })
      for (const vp of MODAL_VIEWPORTS) {
        await page.setViewportSize({ width: vp.width, height: vp.height })
        await inspectMetricBtn.click()
        await assertDialogCenteredAndBounded(page, '运维组件指标详情弹窗', vp)
        await closeTopDialog(page)
      }

      expect(runtimeErrors, '平台侧存在未捕获运行时异常').toEqual([])
    } finally {
      await ctx.close()
    }
  })

  test('2. 租户工作区 25 个路由在 5 档视口（含 1280+AI 侧栏）零溢出且核心前抽屉/弹窗全部居中', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(540_000)

    const ctx = await createContext(browser, fullstack.baseURL)
    const page = await ctx.newPage()
    const runtimeErrors: string[] = []
    page.on('pageerror', (err) => {
      runtimeErrors.push(`pageerror: ${err.message}`)
    })

    try {
      await enterTenant(page, fullstack)

      // 1) 遍历 25 个租户路由 × 5 档视口（含 1280×800 打开 328px AI 侧栏）
      const aiToggle = page.getByTestId('ai-assistant-toggle-btn')
      await page.setViewportSize(PHONE)
      await aiToggle.click()
      const sender = page.getByTestId('ai-sender-input')
      await expect(sender).toBeVisible()
      await expect(sender).toHaveCSS('background-color', /^(oklch\(1 0 0\)|rgb\(255, 255, 255\))$/)
      await page.keyboard.press('Escape')
      await expect(aiToggle).toBeFocused()
      await aiToggle.click()
      await sender.fill('未发送的草稿')
      const original = await sender.elementHandle()
      for (const width of [1280, 1279]) {
        await page.setViewportSize({ width, height: 800 })
        await expect(page.getByRole('dialog', { name: 'AI 助手' })).toHaveCount(width === 1280 ? 0 : 1)
        await expect(sender).toHaveValue('未发送的草稿')
        expect(await sender.evaluate((input, before) => input === before, original)).toBe(true)
      }
      await sender.focus()
      await page.keyboard.press('Escape')
      await expect(sender).toBeHidden()
      const hasAiToggle = await aiToggle.isVisible().catch(() => false)

      const SEEDED_TENANT_TABLE_ROUTES = new Set(['/system/users', '/system/roles', '/system/audit', '/profile'])

      for (const route of TENANT_ROUTES) {
        const expectRows = SEEDED_TENANT_TABLE_ROUTES.has(route)
        await page.goto(route)
        await waitForPageSettled(page, { expectRows })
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

          await assertWorkspaceLayout(page, route, vp)
          if (route === '/system/users') {
            const label = page.locator('#filter-user-department').getByText('全部可见部门')
            await expect(label).toBeVisible()
            expect(await label.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true)
            if (vp.width === PHONE.width) {
              const row = page.locator('tbody tr').first()
              await row.getByRole('button', { name: '更多' }).click()
              await expect(page.getByRole('menuitem', { name: '有效权限' })).toBeVisible()
              await page.keyboard.press('Escape')
              expect(
                await row
                  .locator('td')
                  .last()
                  .evaluate((el) => el.clientWidth),
              ).toBeLessThan(160)
            }
          }
          await inspectAndAssertTableActions(page, route, vp.label, {
            expectRows,
            expectStickyOverflow:
              (route === '/system/users' || route === '/system/roles') &&
              (vp.width <= 1024 || Boolean(vp.openAiSidebar)),
          })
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

      await page.setViewportSize({ width: 1280, height: 800 })
      const effectiveBtn = page.getByRole('button', { name: '有效权限' }).first()
      if (await effectiveBtn.isVisible().catch(() => false)) {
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

      // 切换至暗色模式验证编辑资料与修改密码弹窗，并验证暗色模式下表格操作列右侧固定与不透明背景
      await page.getByRole('button', { name: /切换至暗色模式/ }).click()
      await page.getByRole('button', { name: '修改密码' }).click()
      await assertDialogCenteredAndBounded(page, '修改密码弹窗（暗色）', MODAL_VIEWPORTS[3])
      await closeTopDialog(page)

      await page.goto('/system/users')
      await waitForPageSettled(page)
      await page.setViewportSize({ width: 1024, height: 768 })
      await page.waitForTimeout(120)
      await inspectAndAssertTableActions(page, '/system/users (dark)', '1024x768', {
        expectRows: true,
        expectStickyOverflow: true,
      })
      // 悬停首行验证暗色模式悬停态操作列背景同样 100% 不透明
      const firstUserRow = page.locator('table tbody tr').first()
      await firstUserRow.hover()
      await page.waitForTimeout(120)
      const hoverOpaque = await firstUserRow.evaluate((tr) => {
        const lastCell = tr.lastElementChild as HTMLElement | null
        if (!lastCell) return false
        const bg = window.getComputedStyle(lastCell).backgroundColor.trim().toLowerCase()
        if (!bg || bg === 'transparent') return false
        const rgba = /^rgba\([^,]+,[^,]+,[^,]+,\s*([\d.]+)\s*\)$/.exec(bg)
        if (rgba) return Number.parseFloat(rgba[1]) >= 0.99
        return true
      })
      expect(hoverOpaque, '暗色模式悬停表行时操作列背景必须 100% 不透明').toBe(true)

      await page.setViewportSize({ width: PHONE.width, height: PHONE.height })
      await page.getByRole('button', { name: '打开导航菜单' }).click()
      await assertDialogCenteredAndBounded(page, '租户导航', PHONE)
      await closeTopDialog(page)
      await aiToggle.click()
      await expect(page.getByTestId('ai-assistant-sidebar')).toBeVisible()
      await assertDialogCenteredAndBounded(page, '全局 AI 助手', PHONE)
      await page.keyboard.press('Escape')
      await expect(page.getByTestId('ai-assistant-sidebar')).toBeHidden()

      await page.goto('/system/files')
      await waitForPageSettled(page)
      const empty = page.getByText('暂无文件记录', { exact: true })
      await expect(empty).toBeInViewport({ ratio: 0.95 })
      await page
        .locator('[data-table-scroll="true"]')
        .first()
        .evaluate((el) => {
          el.scrollLeft = el.scrollWidth
        })
      await expect(empty).toBeInViewport({ ratio: 0.95 })
      expect(runtimeErrors, '租户侧存在未捕获运行时异常').toEqual([])
    } finally {
      await ctx.close()
    }
  })

  // 两个租户用例均可单独运行，使用当前临时库的 s3a_e2e_admin。
  async function enterTenant(page: Page, fullstack: FullstackEnv) {
    let initialPassword = ''
    if (!seeded) {
      const seed = await fullstack.seedOrgAuthGoldenSample({
        alphaCode: TENANT_ALPHA_CODE,
        betaCode: TENANT_BETA_CODE,
      })
      seeded = true
      adminUsername = seed.adminUsername
      initialPassword = seed.initialPasswords[seed.adminUsername] ?? ''
      expect(initialPassword, '缺少平台管理员初始密码').toBeTruthy()
    }

    if (!adminPasswordChanged) {
      await loginAndCompleteFirstPasswordChange(page, {
        username: adminUsername,
        initialPassword,
        newPassword: PLATFORM_ADMIN_PASSWORD,
      })
      adminPasswordChanged = true
    } else {
      await page.goto('/login')
      await expect(page.getByRole('heading', { name: '账号登录' })).toBeVisible()
      await page.getByPlaceholder('请输入用户名或邮箱').fill(adminUsername)
      await page.getByPlaceholder('请输入密码').fill(PLATFORM_ADMIN_PASSWORD)
      await page.getByRole('button', { name: '登录' }).click()
    }
    await expect(page).toHaveURL(/\/select-tenant$/, { timeout: 15_000 })
    await page.getByTestId(`tenant-card-${TENANT_ALPHA_CODE}`).click()
    await expect(page.getByTestId('tenant-header-name')).toBeVisible({ timeout: 15_000 })
  }

  test('3. 业务弹窗打开期间触发分片加载失败与全局维护门禁：顶层阻断遮罩位于业务弹窗之上、居中可见、可获焦且阻断底层操作', async ({
    browser,
    fullstack,
  }) => {
    test.setTimeout(120_000)
    const ctx = await createContext(browser, fullstack.baseURL)
    try {
      const page = await ctx.newPage()
      await enterTenant(page, fullstack)
      // 1) 在 /system/users 拦截未加载的 approvals.zod 分片，打开业务弹窗（导出超限 -> 申请全量导出）提交 POST 201 后触发分片失效
      await page.goto('/system/users')
      await waitForPageSettled(page, { expectRows: true })
      await page.route('**/api/v1/tenant/users/exports', (route) => {
        if (route.request().method() === 'POST') {
          return route.fulfill({
            status: 422,
            contentType: 'application/json',
            body: JSON.stringify({
              code: 'EXPORT_ROW_LIMIT_EXCEEDED',
              message: '导出行数超过上限',
              detail: { limit: 1000 },
            }),
          })
        }
        return route.continue()
      })
      await page.route('**/api/v1/tenant/approvals', (route) => {
        if (route.request().method() === 'POST') {
          return route.fulfill({
            status: 201,
            contentType: 'application/json',
            body: JSON.stringify({ approval_id: 'e2e-chunk-reload-check' }),
          })
        }
        return route.continue()
      })
      await page.route(/\/(?:src\/api\/generated\/zod\/approvals\/approvals\.zod|assets\/approvals\.zod)/, (route) =>
        route.abort('failed'),
      )

      await page.getByRole('button', { name: '导出' }).click()
      await page.getByRole('button', { name: '确认导出' }).click()
      await page.getByTestId('request-archive-export-btn').click()
      const approvalDialog = page.locator('[role="dialog"]').last()
      await expect(approvalDialog).toBeVisible({ timeout: 10_000 })
      await approvalDialog.locator('#create-approval-reason').fill('回归验证：弹窗内 POST 成功后分片失效顶层阻断提示')
      await approvalDialog.getByRole('button', { name: '提交全量导出审批' }).click()

      const chunkPrompt = page.getByTestId('chunk-reload-prompt-modal')
      await expect(chunkPrompt).toBeVisible({ timeout: 10_000 })
      await expect(chunkPrompt.getByText('页面已更新，请刷新')).toBeVisible()
      await expect(chunkPrompt.getByText('刚才提交的操作已在服务端执行成功')).toBeVisible()
      await expect(chunkPrompt.getByText(/请勿重复提交/)).toBeVisible()
      await assertDialogCenteredAndBounded(page, '分片失效刷新提示弹窗', MODAL_VIEWPORTS[0])

      const reloadBtn = page.getByTestId('chunk-reload-action-btn')
      await expect(reloadBtn).toBeFocused()

      const chunkStackCheck = await page.evaluate(() => {
        const promptEl = document.querySelector('[data-testid="chunk-reload-prompt-modal"]')
        const actionEl = document.querySelector('[data-testid="chunk-reload-action-btn"]')
        const promptBackdrop = promptEl?.closest<HTMLElement>('[data-slot="modal-backdrop"]') ?? null
        const allBackdrops = Array.from(document.querySelectorAll<HTMLElement>('[data-slot="modal-backdrop"]'))
        const businessBackdrop = allBackdrops.find((el) => el !== promptBackdrop) ?? null
        const btnRect = actionEl?.getBoundingClientRect()
        const hitEl = btnRect
          ? document.elementFromPoint(btnRect.left + btnRect.width / 2, btnRect.top + btnRect.height / 2)
          : null
        return {
          promptInsideRoot: Boolean(promptEl && document.getElementById('root')?.contains(promptEl)),
          promptZIndex: promptBackdrop ? Number.parseInt(window.getComputedStyle(promptBackdrop).zIndex, 10) : 0,
          businessZIndex: businessBackdrop ? Number.parseInt(window.getComputedStyle(businessBackdrop).zIndex, 10) : 0,
          businessInert: Boolean(businessBackdrop?.inert),
          promptInert: Boolean(promptBackdrop?.inert),
          hitMatchesAction: Boolean(actionEl && hitEl && (hitEl === actionEl || actionEl.contains(hitEl))),
        }
      })
      expect(chunkStackCheck.promptInsideRoot).toBe(false)
      expect(chunkStackCheck.promptZIndex).toBeGreaterThan(chunkStackCheck.businessZIndex)
      expect(chunkStackCheck.businessInert).toBe(true)
      expect(chunkStackCheck.promptInert).toBe(false)
      expect(chunkStackCheck.hitMatchesAction).toBe(true)

      await page.keyboard.press('Tab')
      await expect(reloadBtn).toBeFocused()
      await page.keyboard.press('Escape')
      await expect(chunkPrompt).toBeVisible()

      // 2) 新开页面在字典类型弹窗打开期间触发 503 SYSTEM_MAINTENANCE，验证维护门禁同样位于业务弹窗之上、可见且获焦
      const maintPage = await ctx.newPage()
      await maintPage.goto('/system/dictionaries')
      await waitForPageSettled(maintPage)
      await maintPage.getByRole('button', { name: '新建类型' }).click()
      const dictDialog = maintPage.locator('[role="dialog"]').last()
      await expect(dictDialog).toBeVisible({ timeout: 10_000 })

      await maintPage.route('**/api/v1/tenant/dictionaries/types', (route) => {
        if (route.request().method() === 'POST') {
          return route.fulfill({
            status: 503,
            contentType: 'application/json',
            body: JSON.stringify({
              code: 'SYSTEM_MAINTENANCE',
              message: '系统正在计划维护升级，请稍后再试',
              detail: null,
            }),
          })
        }
        return route.continue()
      })

      await dictDialog.getByPlaceholder('如 customer_level').fill(`maint_check_${RUN_TAG}`)
      await dictDialog.getByPlaceholder('如 客户等级').fill('维护遮罩回归检查')
      await dictDialog.getByRole('button', { name: '确认新建' }).click()

      const maintOverlay = maintPage.getByTestId('system-maintenance-overlay')
      await expect(maintOverlay).toBeVisible({ timeout: 10_000 })
      await expect(maintOverlay.getByText('系统正在计划维护升级，请稍后再试')).toBeVisible()

      const checkNowBtn = maintOverlay.getByRole('button', { name: '立即检查恢复状态' })
      await expect(checkNowBtn).toBeFocused()

      const maintStackCheck = await maintPage.evaluate(() => {
        const overlayEl = document.querySelector('[data-testid="system-maintenance-overlay"]')
        const actionEl = Array.from(overlayEl?.querySelectorAll('button') ?? []).find((btn) =>
          btn.textContent.includes('立即检查恢复状态'),
        )
        const maintBackdrop = overlayEl?.closest<HTMLElement>('[data-slot="modal-backdrop"]') ?? null
        const allBackdrops = Array.from(document.querySelectorAll<HTMLElement>('[data-slot="modal-backdrop"]'))
        const businessBackdrop = allBackdrops.find((el) => el !== maintBackdrop) ?? null
        const btnRect = actionEl?.getBoundingClientRect()
        const hitEl = btnRect
          ? document.elementFromPoint(btnRect.left + btnRect.width / 2, btnRect.top + btnRect.height / 2)
          : null
        return {
          overlayInsideRoot: Boolean(overlayEl && document.getElementById('root')?.contains(overlayEl)),
          maintZIndex: maintBackdrop ? Number.parseInt(window.getComputedStyle(maintBackdrop).zIndex, 10) : 0,
          businessZIndex: businessBackdrop ? Number.parseInt(window.getComputedStyle(businessBackdrop).zIndex, 10) : 0,
          businessInert: Boolean(businessBackdrop?.inert),
          maintInert: Boolean(maintBackdrop?.inert),
          hitMatchesAction: Boolean(actionEl && hitEl && (hitEl === actionEl || actionEl.contains(hitEl))),
        }
      })
      expect(maintStackCheck.overlayInsideRoot).toBe(false)
      expect(maintStackCheck.maintZIndex).toBeGreaterThan(maintStackCheck.businessZIndex)
      expect(maintStackCheck.businessInert).toBe(true)
      expect(maintStackCheck.maintInert).toBe(false)
      expect(maintStackCheck.hitMatchesAction).toBe(true)

      await maintPage.keyboard.press('Tab')
      await expect(checkNowBtn).toBeFocused()
      await maintPage.keyboard.press('Escape')
      await expect(maintOverlay).toBeVisible()
    } finally {
      await ctx.close()
    }
  })
})
