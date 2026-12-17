import { randomBytes } from 'node:crypto'
import { mkdirSync } from 'node:fs'
import { expect, test } from '@playwright/test'
import { startFullstackEnv } from './support/fullstack-harness'
import { clickSidebarMenuLink, selectProOptionByText } from './support/ui-helpers'

async function loginAndCompleteFirstPasswordChange(
  page: import('@playwright/test').Page,
  username: string,
  initialPassword: string,
  newPassword: string,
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
}

test('第9批交付端到端验收 · 模型四档授权、单用户与项目预算硬顶、失效画布恢复与节点代码只读解释', async ({
  browser,
}, testInfo) => {
  test.setTimeout(300_000)
  const env = await startFullstackEnv({
    dbPrefix: 'zghmvp_e2e_b9',
    startWorker: true,
    startMockAiProvider: true,
  })
  const ctx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
  })
  const page = await ctx.newPage()
  page.setDefaultTimeout(25_000)

  const errors: string[] = []
  let allowExpected404Console = false
  page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`))
  const watchConsoleErrors = () => {
    page.on('console', (m) => {
      if (m.type() === 'error') {
        const text = m.text()
        if (allowExpected404Console && /status of 404/i.test(text)) return
        errors.push(`console.error: ${text}`)
      }
    })
  }

  const shotDir = process.env.B9_SCREENSHOT_DIR?.trim()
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
    const alphaCode = `e2e_b9_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_b9_b_${id}` })
    const adminPwd = `Test!B9Adm#${id}`

    let platformToken = ''
    let tenantToken = ''
    page.on('response', async (resp) => {
      if (resp.url().endsWith('/api/v1/session/platform') && resp.status() === 200) {
        const body = (await resp.json().catch(() => null)) as { access_token?: string } | null
        if (body?.access_token) platformToken = body.access_token
      }
      if (resp.url().endsWith('/api/v1/session/tenant') && resp.status() === 200) {
        const body = (await resp.json().catch(() => null)) as { access_token?: string } | null
        if (body?.access_token) tenantToken = body.access_token
      }
    })

    const initialAdminPassword = seed.initialPasswords[seed.adminUsername] ?? ''
    await loginAndCompleteFirstPasswordChange(page, seed.adminUsername, initialAdminPassword, adminPwd)

    // 1. 先进入平台管理通过 API 预置 dev_local 模拟供应商、模型与 analysis_chat v8 默认路由
    const enterPlatformBtn = page.getByRole('button', { name: /进入平台管理/ })
    await expect(enterPlatformBtn).toBeVisible({ timeout: 15000 })
    await enterPlatformBtn.click()
    await expect.poll(() => platformToken, { timeout: 15000 }).not.toBe('')

    const pHeaders = { Authorization: `Bearer ${platformToken}`, 'X-Requested-With': 'XMLHttpRequest' }
    const providersRes = await page.request.get(`${env.backendURL}/api/v1/platform/ai/providers`, {
      headers: pHeaders,
    })
    expect(providersRes.ok()).toBe(true)
    const providersJson = (await providersRes.json()) as {
      items: Array<{ provider_code: string; version: number }>
    }
    const devProvider = providersJson.items.find((p) => p.provider_code === 'dev_local')
    expect(devProvider).toBeTruthy()

    const mockUrl = env.mockAiProviderURL
    if (!mockUrl) throw new Error('mockAiProviderURL 未启动')
    const putProvRes = await page.request.put(`${env.backendURL}/api/v1/platform/ai/providers/dev_local`, {
      headers: pHeaders,
      data: {
        enabled: true,
        dev_base_url: `${mockUrl}/v1`,
        api_key: 'sk-e2e-b9-mock-key-123456',
        expected_version: devProvider?.version ?? 1,
      },
    })
    expect(putProvRes.ok(), await putProvRes.text()).toBe(true)

    const createModelRes = await page.request.post(`${env.backendURL}/api/v1/platform/ai/providers/dev_local/models`, {
      headers: pHeaders,
      data: {
        model_name: 'mock-chat',
        display_name: '本地模拟分析模型',
        input_price_per_million: '2.00',
        output_price_per_million: '4.00',
        enabled: true,
      },
    })
    expect(createModelRes.ok(), await createModelRes.text()).toBe(true)
    const createdModel = (await createModelRes.json()) as { model_id: string }

    const routesRes = await page.request.get(`${env.backendURL}/api/v1/platform/ai/scene-routes`, {
      headers: pHeaders,
    })
    expect(routesRes.ok()).toBe(true)
    const routesJson = (await routesRes.json()) as {
      items: Array<{ scene: string; version: number }>
    }
    const analysisRoute = routesJson.items.find((r) => r.scene === 'analysis_chat')
    const putRouteRes = await page.request.put(`${env.backendURL}/api/v1/platform/ai/scene-routes/analysis_chat`, {
      headers: pHeaders,
      data: {
        primary_model_id: createdModel.model_id,
        backup_model_id: null,
        prompt_version: 'v8',
        expected_version: analysisRoute?.version ?? 0,
      },
    })
    expect(putRouteRes.ok(), await putRouteRes.text()).toBe(true)

    // 2. 切入租户 Alpha 工作区
    await page.goto('/select-tenant')
    const alphaButton = page.getByRole('button', { name: new RegExp(alphaCode) })
    await expect(alphaButton).toBeVisible({ timeout: 15000 })
    await alphaButton.click()
    await expect(page.getByTestId('tenant-header-name')).toBeVisible({ timeout: 15000 })
    await expect.poll(() => tenantToken, { timeout: 15000 }).not.toBe('')
    watchConsoleErrors()

    const tHeaders = { Authorization: `Bearer ${tenantToken}`, 'X-Requested-With': 'XMLHttpRequest' }

    // 3. BL-039：进入「AI 管理」->「模型访问授权」，可视化授权模型为 summary 并持久化
    await clickSidebarMenuLink(page, '租户工作区导航', '系统与 AI 配置', 'AI 管理')
    await expect(page.getByTestId('tenant-ai-settings-page')).toBeVisible()
    await page.getByRole('tab', { name: '模型访问授权' }).click()
    await expect(page.getByTestId('tenant-ai-model-tier-grants-card')).toBeVisible()
    await selectProOptionByText(
      page,
      page.getByTestId(`model-tier-grant-select-${createdModel.model_id}`),
      '发送汇总结果（summary）',
    )
    await page.getByTestId('save-model-tier-grants-btn').click()
    await expect(page.getByTestId('model-tier-grants-success')).toBeVisible()
    await shot('b9-01-ai-model-grants-light')

    // 4. BL-032D：切到「预算与预警」设置单用户月度预算 200.00 元与 80% 预警，再到「用量与额度」验证个人预算卡片
    await page.getByRole('tab', { name: '预算与预警' }).click()
    await expect(page.getByTestId('tenant-ai-budget-settings-card')).toBeVisible()
    await page.getByTestId('tenant-user-monthly-budget-input').fill('200.00')
    await page.getByTestId('tenant-budget-warn-percent-input').fill('80')
    await page.getByTestId('save-tenant-budget-settings-btn').click()
    await expect(page.getByTestId('tenant-budget-settings-success')).toBeVisible()
    await shot('b9-02-ai-budget-settings-light')

    await page.getByRole('tab', { name: '用量与额度' }).click()
    const userBudgetCard = page.getByTestId('tenant-ai-user-budget-card')
    await expect(userBudgetCard).toBeVisible()
    await expect(userBudgetCard).toContainText('200.00')
    await expect(userBudgetCard).toContainText('80%')

    // 暗色模式与 1024px 宽度核验零水平溢出
    await page.getByRole('button', { name: /切换至暗色模式/ }).click()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
    await shot('b9-03-ai-usage-budget-dark')

    await page.setViewportSize({ width: 1024, height: 768 })
    await page.getByRole('tab', { name: '模型访问授权' }).click()
    await expect(page.getByTestId('tenant-ai-model-tier-grants-card')).toBeVisible()
    const overflow1024 = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)
    expect(overflow1024).toBe(false)
    await shot('b9-04-ai-grants-1024-dark')

    await page.getByRole('button', { name: /切换至亮色模式/ }).click()
    await page.setViewportSize({ width: 1440, height: 900 })

    // 5. BL-032D：在画布中心创建带月度预算的分析项目，并验证项目共享弹窗展示与更新预算上限
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '分析画布')
    await expect(page.getByRole('button', { name: '新建项目' })).toBeVisible({ timeout: 15000 })
    await page.getByRole('button', { name: '新建项目' }).click()
    const projectName = `第9批预算项目-${id}`
    await page.getByLabel('项目名称').fill(projectName)
    await page.getByTestId('create-project-monthly-budget-input').fill('350.00')
    await page.getByRole('button', { name: '创建项目', exact: true }).click()
    const shareBtn = page.getByRole('button', { name: `项目成员与共享：${projectName}` })
    await expect(shareBtn).toBeVisible({ timeout: 15000 })
    await shareBtn.click()
    const projBudgetSection = page.getByTestId('project-budget-section')
    await expect(projBudgetSection).toBeVisible()
    await expect(projBudgetSection).toContainText('350.00')
    await page.getByTestId('project-monthly-budget-input').fill('450.00')
    await page.getByTestId('project-monthly-budget-save-btn').click()
    await expect(projBudgetSection).toContainText('450.00', { timeout: 15000 })
    await shot('b9-05-project-budget-modal-light')
    await page.getByRole('dialog').getByText('取消', { exact: true }).click()

    // 6. BL-041：直接访问不存在的 canvas_id URL，展示明确恢复提示并支持点击「返回画布中心」
    allowExpected404Console = true
    await page.goto('/analysis/canvas/00000000-0000-4000-8000-000000000999')
    await expect(page.getByText(/原链接指向的画布不存在/)).toBeVisible({ timeout: 15000 })
    allowExpected404Console = false
    await page.getByRole('button', { name: '返回画布中心' }).click()
    await expect(page).toHaveURL(/\/analysis\/canvas\/?$/, { timeout: 15000 })

    // 7. BL-040：通过 API 创建含部门数据集 + SQL 节点的画布，在 NodeEditor 打开节点代码助手执行只读「解释当前代码」
    const dsRes = await page.request.post(`${env.backendURL}/api/v1/tenant/analysis/datasets`, {
      headers: tHeaders,
      data: { name: `第9批部门数据集-${id}`, definition: { kind: 'departments' } },
    })
    expect(dsRes.ok()).toBe(true)
    const dsId = ((await dsRes.json()) as { id: string }).id

    const sqlCvRes = await page.request.post(`${env.backendURL}/api/v1/tenant/analysis/canvases`, {
      headers: tHeaders,
      data: {
        name: `第9批SQL助手画布-${id}`,
        definition: {
          schema_version: 2,
          nodes: [
            { id: 'n_ds', type: 'dataset', config_version: 1, config: { dataset_id: dsId } },
            {
              id: 'n_sql',
              type: 'sql',
              label: '部门统计SQL',
              config_version: 1,
              config: { sql: 'SELECT name, count(*) FROM dataset GROUP BY name' },
            },
          ],
          edges: [
            {
              id: 'e1',
              source: 'n_ds',
              source_port: 'output',
              target: 'n_sql',
              target_port: 'main',
              ordinal: 0,
            },
          ],
        },
      },
    })
    expect(sqlCvRes.ok(), await sqlCvRes.text()).toBe(true)
    const sqlCanvasId = ((await sqlCvRes.json()) as { id: string }).id

    await page.goto(`/analysis/canvas/${sqlCanvasId}`)
    const sqlNodeBtn = page
      .getByRole('region', { name: '分析计划' })
      .getByRole('button', { name: '部门统计SQL', exact: true })
    await expect(sqlNodeBtn).toBeVisible({ timeout: 15000 })
    await sqlNodeBtn.dblclick()
    await expect(page.getByTestId('open-node-explain-fix-btn')).toBeVisible()
    await page.getByTestId('open-node-explain-fix-btn').click()
    await expect(page.getByTestId('node-code-assistant')).toBeVisible()
    await expect(page.getByTestId('node-assistant-diagnostic-select')).toBeVisible()
    await expect(page.getByTestId('node-assistant-fix-btn')).toBeVisible()
    await page.getByTestId('node-assistant-explain-btn').click()
    const explanation = page.getByTestId('node-assistant-explanation')
    await expect(explanation).toBeVisible({ timeout: 15000 })
    await expect(explanation).toContainText(/SQL|分组|统计|COUNT/i)
    await shot('b9-06-node-code-assistant-light')

    expect(errors).toEqual([])
  } finally {
    await ctx.close().catch(() => {})
    await env.stop()
  }
})
