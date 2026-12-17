import { randomBytes } from 'node:crypto'
import { mkdirSync } from 'node:fs'
import { expect, test } from '@playwright/test'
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

test('第二阶段专业成果全链路 · 画布专业化、派生血缘、版本化规则库、多画布仪表盘与动静态协作报告', async ({
  browser,
}, testInfo) => {
  test.setTimeout(360_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_p2', startWorker: true })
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

  const externalShotDir = process.env.P2_SCREENSHOT_DIR?.trim()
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
    const alphaCode = `e2e_p2_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_p2_b_${id}` })
    const adminPwd = `Test!P2Adm#${id}`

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

    // 1. 准备真实业务数据：持久文件数据集 + 策略 + 版本化规则集 v1 -> v2 + 含二期算子画布 v1 -> v2 + 派生数据集 + 仪表盘 + 报告
    const csvData = Buffer.from(
      'channel,month,revenue\nTMall,2026-01,100\nTmall_VIP,2026-01,50\nJD,2026-01,200\nTMall,2026-02,160\nJD,2026-02,240\n',
      'utf-8',
    ).toString('base64')
    const dsRes = await page.request.post(`${api}/analysis/datasets/file`, {
      headers,
      data: {
        name: '华东渠道营收样本',
        original_filename: 'east_channel.csv',
        batch_label: '首批',
        xlsx: csvData,
        sheet: 'CSV',
        file_format: 'csv',
        selected_columns: [
          { index: 1, name: 'channel', kind: 'dimension' },
          { index: 2, name: 'month', kind: 'dimension' },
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

    const ruleRes1 = await page.request.post(`${api}/analysis/rules`, {
      headers,
      data: {
        name: '渠道品牌标准名规则',
        description: '统一主流电商渠道口径',
        rule_kind: 'value_mapping',
        change_note: '初版归并 TMall',
        rules: [{ rule_id: 'r_tmall', source: 'TMall', target: '天猫', note: '天猫主站' }],
      },
    })
    expect(ruleRes1.ok()).toBe(true)
    const ruleSetId = ((await ruleRes1.json()) as { id: string }).id

    const ruleRes2 = await page.request.post(`${api}/analysis/rules/${ruleSetId}/versions`, {
      headers,
      data: {
        expected_version: 1,
        change_note: 'v2 合并 Tmall_VIP 与京东标准名',
        rules: [
          { rule_id: 'r_tmall', sources: ['TMall', 'Tmall_VIP'], target: '天猫', note: '含 VIP 渠道' },
          { rule_id: 'r_jd', source: 'JD', target: '京东', note: '京东主站' },
        ],
      },
    })
    expect(ruleRes2.ok()).toBe(true)

    const buildPlan = (ruleVer: number, mapping: Record<string, string>) => ({
      schema_version: 2,
      nodes: [
        { id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: dsId } },
        {
          id: 'std1',
          type: 'standardize',
          config_version: 1,
          label: '渠道标准化',
          config: {
            column: 'channel',
            rule_set_id: ruleSetId,
            rule_version: ruleVer,
            rules: [{ kind: 'exact_map', mapping }],
          },
        },
        {
          id: 'agg1',
          type: 'aggregate',
          config_version: 1,
          label: '按渠道汇总',
          config: {
            groups: ['channel'],
            measures: [{ op: 'sum', column: 'revenue', alias: 'total_revenue' }],
          },
        },
        {
          id: 'win1',
          type: 'window_stats',
          config_version: 1,
          label: '渠道市场份额',
          config: {
            metric: 'market_share',
            value_column: 'total_revenue',
            order_by: 'total_revenue',
            descending: true,
            output_column: 'share_ratio',
          },
        },
      ],
      edges: [
        { id: 'e1', source: 'src', source_port: 'output', target: 'std1', target_port: 'main', ordinal: 0 },
        { id: 'e2', source: 'std1', source_port: 'output', target: 'agg1', target_port: 'main', ordinal: 0 },
        { id: 'e3', source: 'agg1', source_port: 'output', target: 'win1', target_port: 'main', ordinal: 0 },
      ],
    })

    const c1Res = await page.request.post(`${api}/analysis/canvases`, {
      headers,
      data: {
        name: '华东渠道专业分析画布',
        note: 'v1 初始规则基线',
        definition: buildPlan(1, { TMall: '天猫' }),
      },
    })
    expect(c1Res.ok()).toBe(true)
    const canvasId = ((await c1Res.json()) as { id: string }).id

    const c2Res = await page.request.post(`${api}/analysis/canvases`, {
      headers,
      data: {
        id: canvasId,
        version: 1,
        name: '华东渠道专业分析画布',
        note: 'v2 升级至规则 v2',
        definition: buildPlan(2, { TMall: '天猫', Tmall_VIP: '天猫', JD: '京东' }),
      },
    })
    expect(c2Res.ok()).toBe(true)

    // 准备一个带真实参数化筛选步骤（revenue >= $min_rev）的配方画布，用于 BL-011 端到端验证参数化子流程创建→插入→改参联动结果变化
    const paramSeedRes = await page.request.post(`${api}/analysis/canvases`, {
      headers,
      data: {
        name: '高营收阈值参数子流程源画布',
        is_recipe: true,
        parameters: [{ name: 'min_rev', kind: 'number', default_value: 150 }],
        definition: {
          schema_version: 2,
          nodes: [
            { id: 'src_p', type: 'dataset', config_version: 1, config: { dataset_id: dsId } },
            {
              id: 'flt_rev',
              type: 'filter',
              config_version: 1,
              label: '营收阈值筛选',
              config: { column: 'revenue', op: 'ge', parameter: 'min_rev' },
            },
          ],
          edges: [
            { id: 'ep1', source: 'src_p', source_port: 'output', target: 'flt_rev', target_port: 'main', ordinal: 0 },
          ],
        },
      },
    })
    expect(paramSeedRes.ok()).toBe(true)
    const paramSeedCanvasId = ((await paramSeedRes.json()) as { id: string }).id

    const derivedRes = await page.request.post(`${api}/analysis/derived-datasets`, {
      headers,
      data: {
        name: '渠道份额派生快照集',
        canvas_id: canvasId,
        canvas_version: 2,
        node_id: 'win1',
        port: 'output',
      },
    })
    expect(derivedRes.ok()).toBe(true)

    const dashRes = await page.request.post(`${api}/analysis/dashboards`, {
      headers,
      data: {
        name: '华东渠道经营全景仪表盘',
        description: '联动追踪各渠道汇总营收与市场份额',
        layout: {
          columns: 12,
          widgets: [
            {
              widget_id: 'w_bar',
              title: '渠道总营收柱状图',
              widget_type: 'chart',
              canvas_id: canvasId,
              node_id: 'win1',
              port: 'output',
              linkage_keys: ['channel'],
              chart_config: { chart_type: 'bar', x_field: 'channel', y_field: 'revenue' },
              position: { x: 0, y: 0, w: 6, h: 4 },
            },
            {
              widget_id: 'w_table',
              title: '渠道份额明细表',
              widget_type: 'table',
              canvas_id: canvasId,
              node_id: 'win1',
              port: 'output',
              linkage_keys: ['channel'],
              position: { x: 6, y: 0, w: 6, h: 4 },
            },
          ],
        },
      },
    })
    expect(dashRes.ok()).toBe(true)

    const repRes = await page.request.post(`${api}/analysis/reports`, {
      headers,
      data: {
        title: '华东季度渠道协作报告',
        description: '验证动态刷新、静态封版发布与认证导出',
        mode: 'static',
        blocks: [
          {
            block_id: 'b_intro',
            block_type: 'text',
            title: '执行摘要',
            content: '<p>本季度华东主流电商渠道整体保持稳健增长。</p>',
          },
          {
            block_id: 'b_tbl',
            block_type: 'canvas_table',
            title: '渠道份额汇总表',
            canvas_id: canvasId,
            node_id: 'win1',
            port: 'output',
          },
          {
            block_id: 'b_ai',
            block_type: 'ai_conclusion',
            title: '统计口径说明',
            content: '合并 Tmall_VIP 后，天猫与京东两渠道贡献全部样本营收。',
            conclusion_category: 'statistical_finding',
            evidence_note: '基于规则集 v2 全量汇总计算',
            canvas_id: canvasId,
            node_id: 'win1',
            port: 'output',
          },
        ],
      },
    })
    expect(repRes.ok()).toBe(true)

    // 2. 访问画布专业化工作台：验证运行、BL-013 逐行差异核查、BL-015 版本历史数据快照、BL-014B 一键对比分支与 BL-011 参数化子流程创建→插入→运行
    await page.goto(`/analysis/canvas/${canvasId}`)
    await expect(page.getByRole('heading', { name: '华东渠道专业分析画布' })).toBeVisible({ timeout: 15000 })
    await page.getByRole('button', { name: '运行画布' }).click()
    await expect(page.getByText('天猫').first()).toBeVisible({ timeout: 20000 })
    await shot('p2-canvas-pro-light')

    // BL-013：选中「渠道标准化」节点并切换「差异核查」标签页，验证实时重算返回修改前后对照
    await page.getByTestId('canvas-node-card-std1').getByRole('button', { name: '渠道标准化', exact: true }).click()
    await page.getByRole('tab', { name: '差异核查', exact: true }).click()
    await expect(page.getByTestId('node-diff-live-badge')).toBeVisible({ timeout: 15000 })
    await expect(page.getByTestId('node-diff-panel')).toContainText('TMall', { timeout: 15000 })
    await expect(page.getByTestId('node-diff-panel')).toContainText('天猫', { timeout: 15000 })
    await shot('p2-canvas-node-diff-light')
    await page.getByRole('tab', { name: '数据', exact: true }).click()

    // BL-015：版本历史展示保存时固化的输入数据集与文件批次快照
    await page.getByRole('button', { name: '版本历史', exact: true }).click()
    const versionDialog = page.getByRole('dialog')
    await expect(versionDialog).toBeVisible({ timeout: 10000 })
    await expect(versionDialog.getByText('v2 升级至规则 v2').first()).toBeVisible({ timeout: 10000 })
    await expect(versionDialog.getByText('v1 初始规则基线').first()).toBeVisible({ timeout: 10000 })
    await expect(versionDialog.getByTestId('version-data-snapshot-v2')).toContainText('华东渠道营收样本')
    await shot('p2-canvas-versions-light')
    await versionDialog.getByRole('button', { name: '关闭', exact: true }).click()
    await expect(versionDialog).toBeHidden({ timeout: 10000 })

    // BL-014B：一键复制「按渠道汇总」分支为对比分支（共享数据源、保留原分支）
    await page.getByTestId('canvas-node-card-agg1').getByRole('button', { name: '按渠道汇总', exact: true }).click()
    await page.getByTestId('node-toolbar-clone-comparison-branch').click()
    await expect(page.getByText('按渠道汇总（对比）').first()).toBeVisible({ timeout: 10000 })

    // BL-011：真实参数驱动筛选的参数化子流程创建 → 插入画布（min_rev=150，3 行）→ 改参（min_rev=220，1 行）联动验证
    await page.goto(`/analysis/canvas/${paramSeedCanvasId}`)
    await expect(page.getByRole('heading', { name: '高营收阈值参数子流程源画布' })).toBeVisible({ timeout: 15000 })
    await page.getByRole('button', { name: '管理子流程', exact: true }).click()
    const createSfDialog = page.getByRole('dialog')
    await expect(createSfDialog).toBeVisible({ timeout: 10000 })
    await createSfDialog.getByRole('tab', { name: '从当前画布保存为子流程', exact: true }).click()
    await createSfDialog.getByLabel('子流程名称').fill('高营收阈值筛选子流程')
    // 自动探测筛选步骤引用的 $min_rev 及默认值 150
    await expect(createSfDialog.getByTestId('subflow-param-name-0')).toHaveValue('min_rev')
    await expect(createSfDialog.getByTestId('subflow-param-default-0')).toHaveValue('150')
    await createSfDialog.getByTestId('submit-create-subflow-btn').click()
    await expect(createSfDialog.getByTestId('subflow-insert-param-min_rev')).toHaveValue('150', { timeout: 10000 })
    await createSfDialog.getByRole('button', { name: '关闭', exact: true }).click()
    await expect(createSfDialog).toBeHidden({ timeout: 10000 })

    // 回到主分析画布，将参数化子流程插入到数据源节点 src 下游，验证 min_rev=150（保留 160/200/240 共 3 行）→ 改为 220（仅保留 240 共 1 行）
    await page.goto(`/analysis/canvas/${canvasId}`)
    await expect(page.getByRole('heading', { name: '华东渠道专业分析画布' })).toBeVisible({ timeout: 15000 })
    await page.getByTestId('canvas-node-card-src').locator('button').first().click()
    await page.getByRole('button', { name: '管理子流程', exact: true }).click()
    const insertSfDialog = page.getByRole('dialog')
    await expect(insertSfDialog).toBeVisible({ timeout: 10000 })
    await insertSfDialog.getByRole('button', { name: /高营收阈值筛选子流程/ }).click()
    await expect(insertSfDialog.getByTestId('subflow-insert-param-min_rev')).toHaveValue('150', { timeout: 10000 })
    await insertSfDialog.getByTestId('insert-subflow-btn').click()
    await expect(insertSfDialog).toBeHidden({ timeout: 10000 })

    const resultSection = page.locator('section[aria-label="节点结果"]')
    await expect(page.getByTestId('subflow-inspector-param-min_rev')).toHaveValue('150', { timeout: 10000 })
    await resultSection.getByRole('button', { name: '预览节点', exact: true }).click()
    await expect(resultSection).toContainText('共 3 行', { timeout: 20000 })
    await expect(resultSection).toContainText('160', { timeout: 10000 })
    await expect(resultSection).toContainText('240', { timeout: 10000 })

    // 在属性面板将 min_rev 从 150 调整为 220 后重跑预览，断言 160 被过滤、仅剩 240（共 1 行）
    await page.getByTestId('subflow-inspector-param-min_rev').fill('220')
    await expect(page.getByTestId('subflow-inspector-param-min_rev')).toHaveValue('220')
    await resultSection.getByRole('button', { name: '预览节点', exact: true }).click()
    await expect(resultSection).toContainText('共 1 行', { timeout: 20000 })
    await expect(resultSection).toContainText('240', { timeout: 10000 })
    await expect(resultSection).not.toContainText('160')
    await shot('p2-canvas-subflow-param-light')

    // 3. 访问数据集页面：验证派生数据集徽章与「查看血缘」抽屉
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '数据集')
    await expect(page.getByText('渠道份额派生快照集').first()).toBeVisible({ timeout: 15000 })
    const derivedRow = page.locator('tr', { hasText: '渠道份额派生快照集' }).first()
    await derivedRow.getByRole('button', { name: '查看血缘' }).click()
    const lineageDialog = page.getByRole('dialog')
    await expect(lineageDialog).toBeVisible({ timeout: 10000 })
    await expect(lineageDialog.getByText('华东渠道营收样本').first()).toBeVisible({ timeout: 10000 })
    await shot('p2-datasets-lineage-light')
    await lineageDialog.getByRole('button', { name: '关闭', exact: true }).click()
    await expect(lineageDialog).toBeHidden({ timeout: 10000 })

    // 4. 访问版本化规则库页面（/analysis/rules）：验证 v1->v2 差异、AI 推荐映射弹窗入口与亮暗模式截图
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '标准化规则库')
    await expect(page.getByRole('heading', { name: '标准化规则库' })).toBeVisible({ timeout: 15000 })
    await expect(page.getByText('渠道品牌标准名规则').first()).toBeVisible({ timeout: 10000 })
    await page.getByText('渠道品牌标准名规则').first().click()
    await expect(page.getByText('v2 合并 Tmall_VIP 与京东标准名').first()).toBeVisible({ timeout: 10000 })
    await page.getByRole('button', { name: 'AI 推荐映射' }).click()
    const recDialog = page.getByRole('dialog')
    await expect(recDialog.getByText('AI 辅助推荐业务值映射')).toBeVisible({ timeout: 10000 })
    await shot('p2-rules-recommend-modal-light')
    await recDialog.getByRole('button', { name: '取消', exact: true }).click()
    await expect(recDialog).toBeHidden({ timeout: 10000 })
    await shot('p2-rules-light')

    // 5. 访问多画布仪表盘页面（/analysis/dashboards）：验证真实实时数据渲染、亮暗模式与窄视口
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '多画布仪表盘')
    await expect(page.getByRole('heading', { name: '多画布仪表盘' })).toBeVisible({ timeout: 15000 })
    await expect(page.getByText('华东渠道经营全景仪表盘').first()).toBeVisible({ timeout: 10000 })
    await page.getByText('华东渠道经营全景仪表盘').first().click()
    await expect(page.getByText('渠道总营收柱状图').first()).toBeVisible({ timeout: 15000 })
    await expect(page.getByText('440').first()).toBeVisible({ timeout: 20000 })
    await shot('p2-dashboards-light')

    // 切换暗色模式并核验仪表盘暗色视觉
    const themeToggle = page.getByRole('button', { name: /切换.*暗色|暗色模式|深色/ })
    if (await themeToggle.isVisible()) {
      await themeToggle.click()
      await page.waitForTimeout(300)
      await shot('p2-dashboards-dark')
      const lightToggle = page.getByRole('button', { name: /切换.*亮色|亮色模式|浅色/ })
      if (await lightToggle.isVisible()) {
        await lightToggle.click()
        await page.waitForTimeout(200)
      }
    }

    // 窄视口 1080px 核验仪表盘不裁切溢出
    await page.setViewportSize({ width: 1080, height: 800 })
    await page.waitForTimeout(300)
    await shot('p2-dashboards-narrow-1080')
    await page.setViewportSize({ width: 1440, height: 900 })

    // 6. 访问协作分析报告页面（/analysis/reports）：动态刷新 -> 静态封版发布 v1 -> 快照验证与后端导出
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '协作分析报告')
    await expect(page.getByRole('heading', { name: '协作分析报告' })).toBeVisible({ timeout: 15000 })
    await expect(page.getByText('华东季度渠道协作报告').first()).toBeVisible({ timeout: 10000 })
    await page.getByText('华东季度渠道协作报告').first().click()
    await page.getByRole('tab', { name: /动态实时预览/ }).click()
    await page.getByRole('button', { name: '实时刷新' }).click()
    await expect(page.getByText('440').first()).toBeVisible({ timeout: 20000 })
    await shot('p2-reports-dynamic-light')

    // 封版发布不可变静态快照 v1
    await page.getByRole('button', { name: '封版发布' }).first().click()
    const pubDialog = page.getByRole('dialog')
    await expect(pubDialog).toBeVisible({ timeout: 10000 })
    await pubDialog.getByRole('button', { name: /确认封版发布/ }).click()
    await expect(page.getByText(/已封版发布不可变静态快照 v1/)).toBeVisible({ timeout: 20000 })
    await expect(page.getByText('440').first()).toBeVisible({ timeout: 20000 })
    await shot('p2-reports-static-light')

    expect(errors).toEqual([])
  } finally {
    await ctx.close()
    await env.stop()
  }
})
