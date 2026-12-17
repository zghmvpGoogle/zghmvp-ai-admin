import { randomBytes } from 'node:crypto'
import { mkdirSync } from 'node:fs'
import { expect, test } from '@playwright/test'
import { startFullstackEnv } from './support/fullstack-harness'
import { clickSidebarMenuLink } from './support/ui-helpers'

// 1x1 合法 PNG 字节（用于验证受控图片块上传与鉴权 Blob 展示）
const TINY_PNG_BYTES = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
  'base64',
)

async function loginAndEnterAlpha(
  page: import('@playwright/test').Page,
  username: string,
  initialPassword: string,
  newPassword: string,
  alphaCode: string,
) {
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  await page.goto('/login')
  await page.getByPlaceholder('请输入用户名或邮箱').fill(username)
  await page.getByPlaceholder('请输入密码').fill(initialPassword)
  await button('登录').click()
  await expect(page).toHaveURL(/\/change-password$/, { timeout: 15000 })
  await page.getByPlaceholder('请输入当前密码').fill(initialPassword)
  await page.getByPlaceholder('请输入新密码').fill(newPassword)
  await page.getByPlaceholder('请再次输入新密码').fill(newPassword)
  await button('确认修改密码').click()
  const tenantHeader = page.getByTestId('tenant-header-name')
  const alphaButton = page.getByRole('button', { name: new RegExp(alphaCode) })
  await expect(tenantHeader.or(alphaButton)).toBeVisible({ timeout: 15000 })
  if (await alphaButton.isVisible()) {
    await alphaButton.click()
  }
  await expect(tenantHeader).toBeVisible({ timeout: 15000 })
}

test('第8批交付端到端验收 · 独立工作台概览、仪表盘自由拖拽全屏演示、受控图片与模板品牌样式', async ({
  browser,
}, testInfo) => {
  test.setTimeout(300_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_b8', startWorker: true })
  const ctx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const page = await ctx.newPage()
  page.setDefaultTimeout(25_000)

  const errors: string[] = []
  page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`))
  const watchConsoleErrors = () => {
    page.on('console', (m) => {
      if (m.type() === 'error') errors.push(`console.error: ${m.text()}`)
    })
  }

  const shotDir = process.env.B8_SCREENSHOT_DIR?.trim()
  if (shotDir) {
    mkdirSync(shotDir, { recursive: true })
  }
  const shot = async (name: string) => {
    await page.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true, animations: 'disabled' })
    if (shotDir) {
      await page.screenshot({ path: `${shotDir}/${name}.png`, fullPage: true, animations: 'disabled' })
    }
  }

  try {
    const id = randomBytes(3).toString('hex')
    const alphaCode = `e2e_b8_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_b8_b_${id}` })
    const adminPwd = `Test!B8Adm#${id}`

    let tenantToken = ''
    page.on('response', async (resp) => {
      if (resp.url().endsWith('/api/v1/session/tenant') && resp.status() === 200) {
        const body = (await resp.json().catch(() => null)) as { access_token?: string } | null
        if (body?.access_token) tenantToken = body.access_token
      }
    })

    const initialAdminPassword = seed.initialPasswords[seed.adminUsername] ?? ''
    await loginAndEnterAlpha(page, seed.adminUsername, initialAdminPassword, adminPwd, alphaCode)
    expect(tenantToken).toBeTruthy()
    watchConsoleErrors()

    const api = `${env.backendURL}/api/v1/tenant`
    const headers = { Authorization: `Bearer ${tenantToken}`, 'X-Requested-With': 'XMLHttpRequest' }

    const meRes = await page.request.get(`${env.backendURL}/api/v1/session/me`, { headers })
    expect(meRes.ok()).toBe(true)
    const meJson = (await meRes.json()) as { employee?: { employee_id?: string } }
    const adminEmpId = meJson.employee?.employee_id
    expect(adminEmpId).toBeTruthy()

    // 预置 1 个真实持久文件数据集与策略 + 1 张合法分析画布，供工作台概览、仪表盘与报告全链路使用
    const csvData = Buffer.from(
      'region,channel,revenue\n华东,天猫,1200\n华东,京东,800\n华南,天猫,950\n华北,京东,640\n',
      'utf-8',
    ).toString('base64')
    const dsRes = await page.request.post(`${api}/analysis/datasets/file`, {
      headers,
      data: {
        name: `第8批渠道营收-${id}`,
        original_filename: 'b8_channel.csv',
        batch_label: '首批',
        xlsx: csvData,
        sheet: 'CSV',
        file_format: 'csv',
        selected_columns: [
          { index: 1, name: 'region', kind: 'dimension' },
          { index: 2, name: 'channel', kind: 'dimension' },
          { index: 3, name: 'revenue', kind: 'measure' },
        ],
      },
    })
    expect(dsRes.ok()).toBe(true)
    const dsId = ((await dsRes.json()) as { id: string }).id

    const polRes = await page.request.put(`${api}/analysis/datasets/${dsId}/policies`, {
      headers,
      data: {
        version: 1,
        policies: [
          {
            grantee_type: 'employee',
            grantee_id: adminEmpId,
            effect: 'allow',
            row_scope_mode: 'all_rows',
            allowed_operations: ['read', 'run', 'edit', 'combine', 'code', 'export'],
            model_access_level: 'none',
          },
        ],
      },
    })
    expect(polRes.ok()).toBe(true)

    const canvasResp = await page.request.post(`${api}/analysis/canvases`, {
      headers,
      data: {
        name: `第8批验收画布-${id}`,
        definition: {
          schema_version: 2,
          nodes: [
            { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dsId } },
            {
              id: 'agg_1',
              type: 'aggregate',
              config_version: 1,
              config: { groups: ['region'], measures: [{ op: 'sum', column: 'revenue', alias: 'total_rev' }] },
            },
          ],
          edges: [
            { id: 'e1', source: 'root', source_port: 'output', target: 'agg_1', target_port: 'main', ordinal: 0 },
          ],
        },
      },
    })
    expect(canvasResp.status()).toBe(200)
    const createdCanvas = (await canvasResp.json()) as { id: string }

    // 预置 1 个两组件仪表盘（含自由拖拽坐标）
    const dashResp = await page.request.post(`${api}/analysis/dashboards`, {
      headers,
      data: {
        name: `第8批自由排版看板-${id}`,
        layout: {
          columns: 12,
          widgets: [
            {
              widget_id: 'w_chart',
              title: '大区营收柱图',
              widget_type: 'chart',
              canvas_id: createdCanvas.id,
              node_id: 'agg_1',
              port: 'output',
              position: { x: 0, y: 0, w: 6, h: 4 },
              linkage_keys: ['region'],
              chart_config: { chart_type: 'bar' },
            },
            {
              widget_id: 'w_table',
              title: '大区汇总表',
              widget_type: 'table',
              canvas_id: createdCanvas.id,
              node_id: 'agg_1',
              port: 'output',
              position: { x: 6, y: 0, w: 6, h: 4 },
              linkage_keys: ['region'],
            },
          ],
        },
        global_filters: [],
      },
    })
    expect(dashResp.status()).toBe(200)

    // =========================================================================
    // 1. BL-032A: 独立租户工作台概览首页（/workspace，亮/暗主题与 1024px 视觉验收）
    // =========================================================================
    await page.getByTestId('tenant-workspace-overview-link').click()
    await expect(page).toHaveURL(/\/workspace$/)
    await expect(page.getByTestId('tenant-workspace-overview-page')).toBeVisible()
    await expect(page.getByTestId('workspace-nl-ask-form')).toBeVisible()
    await expect(page.getByTestId('workspace-recent-canvases')).toContainText(`第8批验收画布-${id}`)
    await expect(page.getByTestId('workspace-stat-canvases')).not.toHaveText('0')
    await shot('b8-01-workspace-overview-light')

    // 切换暗色主题核验语义令牌对比度与排版
    await page.getByRole('button', { name: /切换至暗色模式/ }).click()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
    await shot('b8-02-workspace-overview-dark')
    await page.getByRole('button', { name: /切换至亮色模式/ }).click()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-light')

    // =========================================================================
    // 2. BL-028: 仪表盘自由拖拽/键盘排版、全屏演示（inert 隔离与 Esc 退出）与 AI 建议弹窗
    // =========================================================================
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '多画布仪表盘')
    await expect(page).toHaveURL(/\/analysis\/dashboards$/)
    await expect(page.getByTestId('dashboard-widget-w_chart')).toBeVisible()

    // 验证键盘 Shift+ArrowRight 调整组件宽度（6 -> 7 列）并出现「保存布局」
    const dragHandle = page.getByTestId('dashboard-drag-handle-w_chart')
    await dragHandle.focus()
    await page.keyboard.press('Shift+ArrowRight')
    await expect(page.getByTestId('dashboard-widget-w_chart')).toHaveAttribute('data-grid-w', '7')
    await expect(page.getByRole('button', { name: '保存布局' })).toBeVisible()
    await shot('b8-03-dashboard-freeform-edit')

    // 验证真实指针拖动右下角缩放柄（7 -> 6 列）
    const resizeHandle = page.getByTestId('dashboard-resize-handle-w_chart')
    const box = await resizeHandle.boundingBox()
    expect(box).not.toBeNull()
    if (!box) throw new Error('resize handle boundingBox missing')
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.down()
    await page.mouse.move(box.x - 100, box.y + box.height / 2, { steps: 5 })
    await page.mouse.up()
    await expect(page.getByTestId('dashboard-widget-w_chart')).toHaveAttribute('data-grid-w', '6')

    // 保存布局并进入全屏演示模式，验证顶栏置 inert 且 Esc 退出
    await page.getByRole('button', { name: '保存布局' }).click()
    await expect(page.getByText(/已保存仪表盘布局/)).toBeVisible()

    await page.getByTestId('dashboard-fullscreen-btn').click()
    await expect(page.getByTestId('dashboard-presentation-fullscreen')).toBeVisible()
    const headerInert = await page
      .locator('header')
      .first()
      .evaluate((el) => (el as HTMLElement).inert)
    expect(headerInert).toBe(true)
    await shot('b8-04-dashboard-fullscreen')

    await page.keyboard.press('Escape')
    await expect(page.getByTestId('dashboard-presentation-fullscreen')).toHaveCount(0)

    // 打开 AI 建议看板弹窗核验人工确认说明
    await page.getByTestId('open-ai-dashboard-propose-btn').click()
    await expect(page.getByRole('heading', { name: 'AI 智能建议仪表盘布局' })).toBeVisible()
    await page.getByRole('button', { name: '关闭' }).click()

    // =========================================================================
    // 3. BL-009A & BL-031: 租户品牌样式、报告受控图片块上传、静态封版展示与模板库复用
    // =========================================================================
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '协作分析报告')
    await expect(page).toHaveURL(/\/analysis\/reports$/)

    // 配置租户品牌样式
    await page.getByTestId('open-report-brand-settings-btn').click()
    await expect(page.getByRole('heading', { name: '租户报告品牌样式配置' })).toBeVisible()
    await page.getByLabel('品牌页眉主标题').fill('星海经营分析部')
    await page.getByLabel('报告页脚声明').fill('内部机密·授权审阅')
    await page.getByTestId('save-brand-settings-btn').click()
    await expect(page.getByText('已保存租户报告品牌样式配置')).toBeVisible()

    // 新建静态报告并添加受控图片块，上传真实 PNG 后保存并封版发布
    await page.getByRole('button', { name: '新建报告' }).click()
    const createReportDialog = page.getByRole('dialog')
    await createReportDialog.getByLabel(/^报告标题/).fill(`第8批图文品牌报告-${id}`)
    await createReportDialog.getByRole('button', { name: /报告模式/ }).click()
    await page.getByRole('option', { name: /静态报告/ }).click()
    await createReportDialog.getByRole('button', { name: '创建报告' }).click()
    await expect(page.getByText('已创建协作分析报告')).toBeVisible()

    await page.getByTestId('add-report-image-block-btn').click()
    const [fileChooser] = await Promise.all([
      page.waitForEvent('filechooser'),
      page.locator('[data-testid^="upload-image-block-btn-"]').first().click(),
    ])
    await fileChooser.setFiles({
      name: 'quarterly-chart.png',
      mimeType: 'image/png',
      buffer: TINY_PNG_BYTES,
    })
    await expect(page.locator('[data-testid^="editor-image-preview-"] img[src^="blob:"]').first()).toBeVisible({
      timeout: 15000,
    })
    await page.getByRole('button', { name: '保存草稿' }).click()
    await expect(page.getByText(/已保存分析报告/)).toBeVisible()

    // 封版发布静态快照 v1，校验品牌页眉、页脚与受控图片 Blob 渲染
    await page.getByRole('button', { name: '封版发布' }).click()
    await page.getByRole('button', { name: '确认封版发布' }).click()
    await expect(page.getByTestId('snapshot-report-brand-banner')).toContainText('星海经营分析部')
    await expect(page.getByTestId('snapshot-report-brand-footer')).toContainText('内部机密·授权审阅')
    await expect(page.locator('[data-testid^="rendered-image-"] img[src^="blob:"]').first()).toBeVisible()
    await shot('b8-05-report-snapshot-brand-image')

    // 存为可复用模板，验证租户级可见提醒与私有图片自动剥离提示，随后在模板库一键新建报告
    await page.getByTestId('open-save-as-template-btn').click()
    await expect(page.getByText(/全租户分析成员可见/)).toBeVisible()
    await expect(page.getByText(/自动剥离私有受控图片/)).toBeVisible()
    await page.getByTestId('confirm-save-template-btn').click()
    await expect(page.getByText(/已保存可复用报告模板/)).toBeVisible()

    await page.getByTestId('open-report-templates-btn').click()
    await expect(page.getByTestId('report-templates-list')).toContainText(`第8批图文品牌报告-${id} 模板`)
    await page.locator('[data-testid^="use-template-btn-"]').first().click()
    await page.getByTestId('confirm-create-from-template-btn').click()
    await expect(page.getByText(/已基于模板新建分析报告/)).toBeVisible()

    // 1024px 中等桌面视口响应式检查（无横向溢出）
    await page.setViewportSize({ width: 1024, height: 768 })
    await page.getByTestId('tenant-workspace-overview-link').click()
    await expect(page.getByTestId('tenant-workspace-overview-page')).toBeVisible()
    const hasOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 2)
    expect(hasOverflow).toBe(false)
    await shot('b8-06-workspace-1024px')

    expect(errors).toEqual([])
  } finally {
    await ctx.close()
    await env.stop()
  }
})
