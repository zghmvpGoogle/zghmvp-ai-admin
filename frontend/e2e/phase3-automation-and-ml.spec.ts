import { randomBytes } from 'node:crypto'
import { mkdirSync } from 'node:fs'
import { expect, request as playwrightRequest, test } from '@playwright/test'
import { startFullstackEnv } from './support/fullstack-harness'
import { clickSidebarMenuLink } from './support/ui-helpers'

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

test('第三阶段自动化与高级分析全链路 · ML/异常算子与缓存、自主探索/主动洞察、自动化调度与报告人工复核、扩展只读数据源', async ({
  browser,
}, testInfo) => {
  test.setTimeout(360_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_p3', startWorker: true, startMockAiProvider: true })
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

  const externalShotDir = process.env.P3_SCREENSHOT_DIR?.trim()
  if (externalShotDir) {
    mkdirSync(externalShotDir, { recursive: true })
  }
  const shot = async (name: string) => {
    await page.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true, animations: 'disabled' })
    if (externalShotDir) {
      await page.screenshot({
        path: `${externalShotDir}/${name}.png`,
        fullPage: true,
        animations: 'disabled',
      })
    }
  }

  try {
    const id = randomBytes(3).toString('hex')
    const alphaCode = `e2e_p3_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_p3_b_${id}` })
    const adminPwd = `Test!P3Adm#${id}`

    let tenantToken = ''
    page.on('response', async (resp) => {
      if (resp.url().endsWith('/api/v1/session/tenant') && resp.status() === 200) {
        try {
          const body = (await resp.json()) as { access_token?: string }
          if (body.access_token) tenantToken = body.access_token
        } catch {
          // ignore
        }
      }
    })

    await loginAndEnterAlpha(page, seed.adminUsername, seed.initialPasswords[seed.adminUsername], adminPwd, alphaCode)
    watchConsoleErrors()
    expect(tenantToken).toBeTruthy()

    const api = `${env.backendURL}/api/v1/tenant`
    const headers = { Authorization: `Bearer ${tenantToken}`, 'X-Requested-With': 'XMLHttpRequest' }

    const meRes = await page.request.get(`${env.backendURL}/api/v1/session/me`, { headers })
    expect(meRes.ok()).toBe(true)
    const meJson = (await meRes.json()) as { employee?: { employee_id?: string } }
    const adminEmpId = meJson.employee?.employee_id
    expect(adminEmpId).toBeTruthy()

    // 配置真实的平台 AI 供应商、模型与 analysis_chat 场景默认路由，再为该真实模型持久化授予 summary 档位（无占位 UUID）
    const platApiCtx = await playwrightRequest.newContext({ baseURL: env.backendURL })
    let realModelId = ''
    try {
      const platLogin = await platApiCtx.post('/api/v1/session/login', {
        data: { login: seed.adminUsername, password: adminPwd },
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
      })
      expect(platLogin.ok(), await platLogin.text()).toBe(true)
      const loginToken = ((await platLogin.json()) as { access_token: string }).access_token

      const enterPlat = await platApiCtx.post('/api/v1/session/platform', {
        headers: { Authorization: `Bearer ${loginToken}`, 'X-Requested-With': 'XMLHttpRequest' },
      })
      expect(enterPlat.ok(), await enterPlat.text()).toBe(true)
      const platToken = ((await enterPlat.json()) as { access_token: string }).access_token
      const platHeaders = { Authorization: `Bearer ${platToken}`, 'X-Requested-With': 'XMLHttpRequest' }

      const mockAiProviderURL = env.mockAiProviderURL
      expect(mockAiProviderURL).toBeTruthy()
      if (!mockAiProviderURL) throw new Error('mockAiProviderURL 未启动')

      const putProv = await platApiCtx.put('/api/v1/platform/ai/providers/dev_local', {
        headers: platHeaders,
        data: {
          enabled: true,
          api_key: 'sk-e2e-p3-local-mock-123456',
          clear_api_key: false,
          dev_base_url: `${mockAiProviderURL}/v1`,
          expected_version: 0,
        },
      })
      expect(putProv.ok(), await putProv.text()).toBe(true)

      const createModel = await platApiCtx.post('/api/v1/platform/ai/providers/dev_local/models', {
        headers: platHeaders,
        data: {
          model_name: 'mock-chat',
          display_name: '本地核准模拟主模型',
          input_price_per_million: 2,
          output_price_per_million: 8,
          enabled: true,
        },
      })
      expect(createModel.ok(), await createModel.text()).toBe(true)
      realModelId = ((await createModel.json()) as { model_id: string }).model_id
      expect(realModelId).toBeTruthy()

      const putRoute = await platApiCtx.put('/api/v1/platform/ai/scene-routes/analysis_chat', {
        headers: platHeaders,
        data: {
          primary_model_id: realModelId,
          backup_model_id: null,
          prompt_version: 'v5',
          expected_version: 0,
        },
      })
      expect(putRoute.ok(), await putRoute.text()).toBe(true)
    } finally {
      await platApiCtx.dispose()
    }

    const settingsRes = await page.request.get(`${api}/settings`, { headers })
    expect(settingsRes.ok()).toBe(true)
    const settingsJson = (await settingsRes.json()) as { config_version: number }
    const grantRes = await page.request.put(`${api}/settings`, {
      headers,
      data: {
        expected_version: settingsJson.config_version,
        changes: [
          {
            key: 'analysis.model_tier_grants',
            action: 'set',
            value: JSON.stringify({ [realModelId]: 'summary' }),
          },
        ],
      },
    })
    expect(grantRes.ok()).toBe(true)

    // 1. 准备真实市场数据集（非涉人）+ 含三期高级算子画布（异常检测 + K-Means 聚类）+ 定期报告 + 自动报告调度
    const csvLines = [
      'city,month,revenue,orders',
      '华东一城,2026-01,100,20',
      '华东一城,2026-02,108,22',
      '华东一城,2026-03,104,21',
      '华东一城,2026-04,110,23',
      '华东一城,2026-05,105,21',
      '华东一城,2026-06,680,95',
      '华南一城,2026-01,210,45',
      '华南一城,2026-02,215,47',
      '华南一城,2026-03,205,44',
      '华南一城,2026-04,220,48',
      '华南一城,2026-05,212,46',
      '华南一城,2026-06,218,47',
    ]
    const csvData = Buffer.from(`${csvLines.join('\n')}\n`, 'utf-8').toString('base64')
    const dsRes = await page.request.post(`${api}/analysis/datasets/file`, {
      headers,
      data: {
        name: '三期市场营收序列样本',
        original_filename: 'p3_market_series.csv',
        batch_label: '首批样本',
        xlsx: csvData,
        sheet: 'CSV',
        file_format: 'csv',
        selected_columns: [
          { index: 1, name: 'city', kind: 'dimension' },
          { index: 2, name: 'month', kind: 'dimension' },
          { index: 3, name: 'revenue', kind: 'measure' },
          { index: 4, name: 'orders', kind: 'measure' },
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
            model_access_level: 'summary',
          },
        ],
      },
    })
    expect(polRes.ok()).toBe(true)

    const canvasRes = await page.request.post(`${api}/analysis/canvases`, {
      headers,
      data: {
        name: '三期高级分析与异常排查画布',
        note: '含异常检测与 K-Means 聚类算子',
        definition: {
          schema_version: 2,
          nodes: [
            { id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: dsId } },
            {
              id: 'anom1',
              type: 'anomaly_detect',
              config_version: 1,
              label: '营收异常检测',
              config: {
                value_column: 'revenue',
                method: 'zscore',
                threshold: 2.0,
                output_score_column: 'anomaly_score',
                output_flag_column: 'is_anomaly',
              },
            },
            {
              id: 'cls1',
              type: 'ml_cluster',
              config_version: 1,
              label: '营收订单聚类',
              config: {
                feature_columns: ['revenue', 'orders'],
                k: 2,
                standardize: true,
                max_iter: 50,
                seed: 42,
                output_column: 'cluster_id',
              },
            },
          ],
          edges: [
            { id: 'e1', source: 'src', source_port: 'output', target: 'anom1', target_port: 'main', ordinal: 0 },
            { id: 'e2', source: 'anom1', source_port: 'output', target: 'cls1', target_port: 'main', ordinal: 0 },
          ],
        },
      },
    })
    expect(canvasRes.ok()).toBe(true)
    const canvasId = ((await canvasRes.json()) as { id: string }).id

    const repRes = await page.request.post(`${api}/analysis/reports`, {
      headers,
      data: {
        title: '三期自动化经营周报',
        description: '用于验证自动定期报告人工复核发布门禁',
        mode: 'static',
        blocks: [
          {
            block_id: 'b_text',
            block_type: 'text',
            title: '周期概览',
            content: '<p>本周自动巡检已完成，等待人工审核后正式封版。</p>',
          },
          {
            block_id: 'b_cls',
            block_type: 'canvas_table',
            title: '聚类分群结果表',
            canvas_id: canvasId,
            node_id: 'cls1',
            port: 'output',
          },
        ],
      },
    })
    expect(repRes.ok()).toBe(true)
    const reportId = ((await repRes.json()) as { id: string }).id

    const schedRes = await page.request.post(`${api}/analysis/schedules`, {
      headers,
      data: {
        name: '每周一经营周报自动生成',
        description: '每周一 09:00 生成待复核草稿',
        target_kind: 'auto_report',
        report_id: reportId,
        trigger_kind: 'cron',
        cron_expr: '0 9 * * 1',
        timezone: 'Asia/Shanghai',
      },
    })
    expect(schedRes.ok()).toBe(true)

    // 2. 画布工作台：运行三期 ML/异常算子 -> 验证评估与方法局限卡片 -> 增量缓存弹层 -> 自主探索与主动洞察工作台
    await page.goto(`/analysis/canvas/${canvasId}`)
    await expect(page.getByRole('heading', { name: '三期高级分析与异常排查画布' })).toBeVisible({ timeout: 15000 })
    await page.getByRole('button', { name: '运行画布' }).click()
    await expect(page.getByText(/轮廓系数|模型评估与方法局限|局限/).first()).toBeVisible({ timeout: 25000 })
    await shot('p3-canvas-ml-light')

    // 打开增量节点缓存弹层，确认存在缓存条目并可查看开关
    await page.getByRole('button', { name: '节点缓存' }).click()
    await expect(page.getByText('增量节点缓存').first()).toBeVisible({ timeout: 10000 })
    await page.keyboard.press('Escape')

    // 打开按需懒加载的「自主探索」右侧停靠工作台 -> 启动任务 -> 画布实时工作副本预览 -> 步进/流式/暂停/恢复/撤销 -> 主动洞察
    await page.getByRole('button', { name: '自主探索' }).click()
    const autoDialog = page.getByRole('dialog')
    await expect(autoDialog).toBeVisible({ timeout: 15000 })
    await expect(autoDialog).toHaveAttribute('data-testid', 'autonomous-side-workbench')
    await expect(autoDialog.getByText(/有界自主探索与主动洞察/).first()).toBeVisible({ timeout: 10000 })
    await autoDialog.getByPlaceholder(/例如|探索|目标/).fill('排查华东营收峰值异常并验证分群结构')
    await autoDialog.getByRole('button', { name: '启动自主探索' }).click()
    await expect(autoDialog.getByText('排查华东营收峰值异常并验证分群结构').first()).toBeVisible({ timeout: 15000 })

    // 左侧画布立即进入「隔离工作副本实时预览」模式并明确标注正式画布未改动
    const previewBanner = page.getByTestId('autonomous-canvas-preview-banner')
    await expect(previewBanner).toBeVisible({ timeout: 10000 })
    await expect(previewBanner.getByTestId('autonomous-official-unchanged-chip')).toContainText('正式画布 v1 未改动')

    // 推进一步自主探索（经真实核准模型网关决策）并核验模型徽章、画布实时新增节点与认识论分级徽章
    const stepBtn = autoDialog.getByTestId('step-autonomous-task-btn')
    await expect(stepBtn).toBeVisible({ timeout: 15000 })
    await stepBtn.click()
    await expect(autoDialog.getByTestId('autonomous-step-model-1')).toContainText('mock-chat', { timeout: 15000 })
    await expect(autoDialog.getByTestId('autonomous-step-rationale-1')).toBeVisible({ timeout: 15000 })
    await expect(autoDialog.getByTestId('autonomous-executed-badge')).toContainText('已隔离执行验证', {
      timeout: 10000,
    })
    await expect(autoDialog.getByTestId('autonomous-step-executed-1')).toContainText('已执行验证', { timeout: 10000 })
    await expect(autoDialog.getByTestId('autonomous-step-exec-summary-1')).toContainText('实测指标摘要', {
      timeout: 10000,
    })
    await expect(autoDialog.getByTestId('budget-tokens-actual-badge')).toContainText('网关真实计量', { timeout: 10000 })
    await expect(autoDialog.getByTestId('autonomous-step-tokens-1')).toContainText('实际消耗 48 Token', {
      timeout: 10000,
    })
    await expect(autoDialog.getByTestId('epistemic-badge-statistical_finding').first()).toContainText('统计发现', {
      timeout: 15000,
    })
    await expect(previewBanner.getByTestId('canvas-preview-metrics')).toContainText('新增 1 节点', { timeout: 10000 })
    await shot('p3-autonomous-explore-light')

    // 暗色模式与 1080px 窄视口视觉核验（画布实时预览 + 右侧停靠探索工作台同屏无挤压）
    const autoThemeToggle = page.getByRole('button', { name: /切换.*暗色|暗色模式|深色/ })
    if (await autoThemeToggle.isVisible()) {
      await autoThemeToggle.click()
      await page.waitForTimeout(250)
      await shot('p3-autonomous-explore-dark')
      const autoLightToggle = page.getByRole('button', { name: /切换.*亮色|亮色模式|浅色/ })
      if (await autoLightToggle.isVisible()) {
        await autoLightToggle.click()
        await page.waitForTimeout(200)
      }
    }
    await page.setViewportSize({ width: 1080, height: 800 })
    await page.waitForTimeout(250)
    await shot('p3-autonomous-explore-narrow-1080')
    await page.setViewportSize({ width: 1440, height: 900 })

    // 画布顶部实时控制条：暂停 -> 恢复 -> 单步撤销 -> 校验画布预览节点回退且正式画布全程 v1 零改动
    await previewBanner.getByTestId('canvas-preview-pause-btn').click()
    await expect(previewBanner.getByTestId('canvas-preview-status-chip')).toContainText('已暂停', { timeout: 10000 })
    await previewBanner.getByTestId('canvas-preview-resume-btn').click()
    await expect(previewBanner.getByTestId('canvas-preview-status-chip')).toContainText('探索中', { timeout: 10000 })
    await previewBanner.getByTestId('canvas-preview-undo-btn').click()
    await expect(previewBanner.getByTestId('canvas-preview-metrics')).toContainText('新增 0 节点', { timeout: 10000 })

    // 流式连续探索：自动连续推进并在左侧画布实时新增节点
    await autoDialog.getByTestId('stream-autonomous-task-btn').click()
    await expect(previewBanner.getByTestId('canvas-preview-metrics')).toContainText(/新增 [1-9]\d* 节点/, {
      timeout: 25000,
    })
    // 终止任务后核验正式画布版本与节点定义全程零改动
    const stopPreviewBtn = previewBanner.getByTestId('canvas-preview-stop-btn')
    if (await stopPreviewBtn.isVisible()) {
      await stopPreviewBtn.click()
      await expect(previewBanner.getByTestId('canvas-preview-status-chip')).toContainText('已终止', { timeout: 10000 })
    }
    const officialCanvasCheck = await page.request.get(`${api}/analysis/canvases/${canvasId}`, { headers })
    expect(officialCanvasCheck.ok()).toBe(true)
    const officialCanvasJson = (await officialCanvasCheck.json()) as {
      version: number
      definition: { nodes: unknown[] }
    }
    expect(officialCanvasJson.version).toBe(1)
    expect(officialCanvasJson.definition.nodes.length).toBe(3)

    // 切换主动洞察标签页 -> 一键生成主动洞察
    await autoDialog.getByRole('tab', { name: /主动洞察/ }).click()
    await autoDialog.getByRole('button', { name: '生成主动洞察' }).click()
    await expect(autoDialog.getByText(/已生成.*条认识论分级主动洞察|客观事实|统计发现|方法局限/).first()).toBeVisible({
      timeout: 15000,
    })
    await autoDialog.getByRole('button', { name: /关闭/ }).first().click()
    await expect(autoDialog).toBeHidden({ timeout: 10000 })

    // 3. 自动化调度中心（/analysis/schedules）：侧栏进入 -> 亮色/暗色/1080px 截图 -> 立即触发 -> 审核草稿 -> 批准正式发布
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '自动化调度')
    await expect(page.getByText('每周一经营周报自动生成').first()).toBeVisible({ timeout: 15000 })
    await shot('p3-schedules-light')

    // 暗色模式视觉校验
    const themeToggle = page.getByRole('button', { name: /切换.*暗色|暗色模式|深色/ })
    if (await themeToggle.isVisible()) {
      await themeToggle.click()
      await page.waitForTimeout(300)
      await shot('p3-schedules-dark')
      const lightToggle = page.getByRole('button', { name: /切换.*亮色|亮色模式|浅色/ })
      if (await lightToggle.isVisible()) {
        await lightToggle.click()
        await page.waitForTimeout(200)
      }
    }

    // 1080px 窄视口视觉校验
    await page.setViewportSize({ width: 1080, height: 800 })
    await page.waitForTimeout(300)
    await shot('p3-schedules-narrow-1080')
    await page.setViewportSize({ width: 1440, height: 900 })

    // 打开运行台账并立即触发自动报告 -> 生成待人工复核草稿 -> 审核草稿 -> 批准并正式发布
    const schedRow = page.locator('tr', { hasText: '每周一经营周报自动生成' }).first()
    await schedRow.getByRole('button', { name: /运行台账|台账\/复核/ }).click()
    const runsDialog = page.getByRole('dialog')
    await expect(runsDialog).toBeVisible({ timeout: 10000 })
    await runsDialog.getByRole('button', { name: '立即触发' }).click()
    await expect(runsDialog.getByRole('button', { name: '审核草稿' }).first()).toBeVisible({ timeout: 25000 })
    await runsDialog.getByRole('button', { name: '审核草稿' }).first().click()

    const reviewDialog = page.getByRole('dialog', { name: '自动定期报告人工复核门禁' })
    await expect(reviewDialog).toBeVisible({ timeout: 15000 })
    await expect(reviewDialog.getByText('聚类分群结果表').first()).toBeVisible({ timeout: 15000 })
    await shot('p3-schedule-review-light')

    await reviewDialog.getByRole('button', { name: '批准并正式发布' }).click()
    await expect(page.getByText(/已批准并正式发布|已发布/).first()).toBeVisible({ timeout: 20000 })
    await expect(reviewDialog).toBeHidden({ timeout: 10000 })

    // 显式关闭运行台账弹窗（精确匹配底部「关闭」按钮，避免命中提示条关闭按钮）
    await runsDialog.getByRole('button', { name: '关闭', exact: true }).click()
    await expect(runsDialog).toBeHidden({ timeout: 10000 })

    // 4. 扩展只读数据源配置 UI（/analysis/data-sources）：核验 http_json 选项、安全提示与受控非密配置字段
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '数据源')
    await expect(page.getByRole('button', { name: '新建数据源' })).toBeVisible({ timeout: 15000 })
    await page.getByRole('button', { name: '新建数据源' }).click()
    const dsDialog = page.getByRole('dialog')
    await expect(dsDialog).toBeVisible({ timeout: 10000 })
    // 切换数据源类型为 HTTPS JSON API 并确认默认端口与安全提示出现
    const kindTrigger = dsDialog.getByRole('button', { name: /PostgreSQL/ }).first()
    if (await kindTrigger.isVisible()) {
      await kindTrigger.click()
      const httpOpt = page.getByRole('option', { name: /HTTPS JSON/ }).first()
      await expect(httpOpt).toBeVisible({ timeout: 5000 })
      await httpOpt.click()
      await expect(dsDialog.getByText(/HTTPS|SSRF|只读|重定向/).first()).toBeVisible({ timeout: 5000 })
    }
    await shot('p3-datasources-extended-light')
    await page.keyboard.press('Escape')

    expect(errors).toEqual([])
  } finally {
    await ctx.close()
    await env.stop()
  }
})
