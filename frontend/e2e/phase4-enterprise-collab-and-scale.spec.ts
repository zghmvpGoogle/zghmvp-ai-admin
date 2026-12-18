import { randomBytes } from 'node:crypto'
import { mkdirSync } from 'node:fs'
import { expect, test, type Page } from '@playwright/test'
import { startFullstackEnv } from './support/fullstack-harness'

async function loginFirstTime(
  page: Page,
  username: string,
  initialPassword: string,
  newPassword: string,
): Promise<void> {
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  await page.goto('/login')
  await page.getByPlaceholder('请输入用户名或邮箱').fill(username)
  await page.getByPlaceholder('请输入密码').fill(initialPassword)
  await button('登录').click()
  await expect(page).toHaveURL(/\/change-password$/, { timeout: 15_000 })
  await page.getByPlaceholder('请输入当前密码').fill(initialPassword)
  await page.getByPlaceholder('请输入新密码').fill(newPassword)
  await page.getByPlaceholder('请再次输入新密码').fill(newPassword)
  await button('确认修改密码').click()
}

async function enterAlphaWorkspace(page: Page, alphaCode: string): Promise<void> {
  const tenantHeader = page.getByTestId('tenant-header-name')
  const alphaButton = page.getByRole('button', { name: new RegExp(alphaCode) })
  await expect(tenantHeader.or(alphaButton)).toBeVisible({ timeout: 15_000 })
  if (await alphaButton.isVisible()) {
    await alphaButton.click()
  }
  await expect(tenantHeader).toBeVisible({ timeout: 15_000 })
}

test('第四阶段企业协作与规模全链路 · 套餐 Q55 与配额总览、画布在线/软锁与三方冲突合并、双人成果审核、外部分享默认关闭→匿名只读查看→即时撤销', async ({
  browser,
}, testInfo) => {
  test.setTimeout(360_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_p4', startWorker: true })
  const adminCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const reviewerCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const anonCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })

  const page = await adminCtx.newPage()
  const reviewerPage = await reviewerCtx.newPage()
  const anonPage = await anonCtx.newPage()
  page.setDefaultTimeout(25_000)
  reviewerPage.setDefaultTimeout(25_000)
  anonPage.setDefaultTimeout(25_000)

  const errors: string[] = []
  let allowExpectedConflict409 = false
  let allowExpectedOffline = false
  let allowExpectedRevoked404 = false
  const watchPageErrors = (target: Page, label: string) => {
    target.on('pageerror', (err) => {
      errors.push(`[${label}] pageerror: ${err.message}`)
    })
  }
  const watchConsoleErrors = (target: Page, label: string) => {
    target.on('console', (msg) => {
      if (msg.type() !== 'error') return
      const text = msg.text()
      if (
        allowExpectedConflict409 &&
        (label === 'admin' || label === 'reviewer') &&
        (text.includes('409') || text.includes('Conflict'))
      ) {
        return
      }
      if (
        allowExpectedOffline &&
        label === 'admin' &&
        (text.includes('ERR_INTERNET_DISCONNECTED') ||
          text.includes('Failed to load resource') ||
          text.includes('WebSocket'))
      ) {
        return
      }
      if (
        allowExpectedRevoked404 &&
        label === 'anon' &&
        (text.includes('404') || text.includes('Failed to load resource'))
      ) {
        return
      }
      errors.push(`[${label}] console.error: ${text}`)
    })
  }
  watchPageErrors(page, 'admin')
  watchPageErrors(reviewerPage, 'reviewer')
  watchPageErrors(anonPage, 'anon')
  // 匿名公开只读页全程禁止出现 401/403/500 等任何未预期控制台错误（包括会话刷新 401）
  watchConsoleErrors(anonPage, 'anon')

  const externalShotDir = process.env.P4_SCREENSHOT_DIR?.trim()
  if (externalShotDir) {
    mkdirSync(externalShotDir, { recursive: true })
  }
  const shot = async (target: Page, name: string) => {
    await target.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true, animations: 'disabled' })
    if (externalShotDir) {
      await target.screenshot({
        path: `${externalShotDir}/${name}.png`,
        fullPage: true,
        animations: 'disabled',
      })
    }
  }

  try {
    const id = randomBytes(3).toString('hex')
    const alphaCode = `e2e_p4_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_p4_b_${id}` })
    const adminPwd = `Test!P4Adm#${id}`
    const r1Username = 'golden_r1'
    const r1InitialPwd = seed.initialPasswords[r1Username]
    expect(r1InitialPwd).toBeTruthy()
    const r1Pwd = `Test!P4Rev#${id}`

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

    let r1Token = ''
    reviewerPage.on('response', async (resp) => {
      if (resp.url().endsWith('/api/v1/session/tenant') && resp.status() === 200) {
        try {
          const body = (await resp.json()) as { access_token?: string }
          if (body.access_token) r1Token = body.access_token
        } catch {
          // ignore
        }
      }
    })

    // 1. 管理员首次登录改密 -> 先进入平台管理检查套餐 Q55 商业配额列与表单分组（P4-06）
    await loginFirstTime(page, seed.adminUsername, seed.initialPasswords[seed.adminUsername], adminPwd)
    watchConsoleErrors(page, 'admin')
    await page.getByRole('button', { name: /进入平台管理/ }).click()
    await page.goto('/platform/plans')
    await expect(page.getByText('分析配额（Q55）').first()).toBeVisible({ timeout: 15_000 })
    await page.getByRole('button', { name: '新建套餐' }).click()
    const planDialog = page.getByRole('dialog')
    await expect(planDialog).toBeVisible({ timeout: 10_000 })
    await expect(planDialog.getByText('基础资源与 AI 配额')).toBeVisible()
    await expect(planDialog.getByText('分析平台商业配额（Q55）')).toBeVisible()
    await expect(planDialog.getByText('最大活跃分析项目数')).toBeVisible()
    await expect(planDialog.getByText('最大分析并发运行数')).toBeVisible()
    await expect(planDialog.getByText('最大启用后台调度数')).toBeVisible()
    await expect(planDialog.getByText('最大有效外部分享链接数')).toBeVisible()
    await expect(planDialog.getByText('分析历史版本留存天数')).toBeVisible()
    await shot(page, 'p4-platform-plans-q55-light')
    await page.keyboard.press('Escape')
    await expect(planDialog).toBeHidden({ timeout: 10_000 })

    // 2. 切入 Alpha 租户工作区，通过真实 API 准备双人协作项目、数据集、画布、已封版静态报告与仪表盘
    await page.goto('/select-tenant')
    await enterAlphaWorkspace(page, alphaCode)
    expect(tenantToken).toBeTruthy()

    const api = `${env.backendURL}/api/v1/tenant`
    const headers = { Authorization: `Bearer ${tenantToken}`, 'X-Requested-With': 'XMLHttpRequest' }

    const meRes = await page.request.get(`${env.backendURL}/api/v1/session/me`, { headers })
    expect(meRes.ok(), await meRes.text()).toBe(true)
    const adminEmpId = ((await meRes.json()) as { employee?: { employee_id?: string } }).employee?.employee_id
    expect(adminEmpId).toBeTruthy()

    const empListRes = await page.request.get(`${api}/users/employees?page=1&page_size=50`, { headers })
    expect(empListRes.ok(), await empListRes.text()).toBe(true)
    const empItems = (
      (await empListRes.json()) as {
        items: Array<{
          employee_id: string
          employee_no: string
          primary_department: { department_id: string }
        }>
      }
    ).items
    const r1Emp = empItems.find((item) => item.employee_no === 'R1')
    if (!r1Emp) {
      throw new Error('黄金样表中未找到 R1 员工记录')
    }
    const r1EmpId = r1Emp.employee_id
    const r1DeptId = r1Emp.primary_department.department_id

    const roleRes = await page.request.post(`${api}/roles`, {
      headers,
      data: {
        code: `p4_editor_${id}`,
        name: '四期协作分析编辑审核员',
        permission_codes: [
          'analysis:canvas:read',
          'analysis:canvas:manage',
          'analysis:canvas:execute',
          'analysis:dataset:read',
          'analysis:dataset:manage',
        ],
        data_scope: { type: 'all' },
      },
    })
    expect(roleRes.ok(), await roleRes.text()).toBe(true)
    const roleId = ((await roleRes.json()) as { role_id: string }).role_id

    const assignRes = await page.request.post(`${api}/roles/assignments`, {
      headers,
      data: {
        employee_id: r1EmpId,
        role_id: roleId,
        department_id: r1DeptId,
      },
    })
    expect(assignRes.ok(), await assignRes.text()).toBe(true)

    const projRes = await page.request.post(`${api}/analysis/projects`, {
      headers,
      data: {
        name: '四期企业协作分析项目',
        description: '验证在线协同、三方合并、双人成果审核与外部分享',
        members: [{ grantee_type: 'employee', grantee_id: r1EmpId, role: 'editor' }],
      },
    })
    expect(projRes.ok(), await projRes.text()).toBe(true)
    const projectId = ((await projRes.json()) as { id: string }).id

    const csvLines = [
      'region,month,revenue,orders',
      '华东,2026-01,3200,48',
      '华东,2026-02,3580,52',
      '华南,2026-01,2410,36',
      '华南,2026-02,2790,41',
      '华北,2026-01,1960,29',
      '华北,2026-02,2180,33',
    ]
    const csvData = Buffer.from(`${csvLines.join('\n')}\n`, 'utf-8').toString('base64')
    const dsRes = await page.request.post(`${api}/analysis/datasets/file`, {
      headers,
      data: {
        project_id: projectId,
        name: '四期区域经营数据',
        original_filename: 'p4_regional_ops.csv',
        batch_label: '四期首批样本',
        xlsx: csvData,
        sheet: 'CSV',
        file_format: 'csv',
        selected_columns: [
          { index: 1, name: 'region', kind: 'dimension' },
          { index: 2, name: 'month', kind: 'dimension' },
          { index: 3, name: 'revenue', kind: 'measure' },
          { index: 4, name: 'orders', kind: 'measure' },
        ],
      },
    })
    expect(dsRes.ok(), await dsRes.text()).toBe(true)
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
          {
            grantee_type: 'employee',
            grantee_id: r1EmpId,
            effect: 'allow',
            row_scope_mode: 'all_rows',
            allowed_operations: ['read', 'run', 'edit', 'combine', 'code', 'export'],
            model_access_level: 'summary',
          },
        ],
      },
    })
    expect(polRes.ok(), await polRes.text()).toBe(true)

    const initialDefinition = {
      schema_version: 2,
      nodes: [
        { id: 'src', type: 'dataset', config_version: 1, label: '区域经营源表', config: { dataset_id: dsId } },
        {
          id: 'agg1',
          type: 'aggregate',
          config_version: 1,
          label: '初始区域汇总',
          config: {
            groups: ['region'],
            measures: [{ op: 'sum', column: 'revenue', alias: 'total_revenue' }],
          },
        },
      ],
      edges: [{ id: 'e1', source: 'src', source_port: 'output', target: 'agg1', target_port: 'main', ordinal: 0 }],
    }

    const canvasRes = await page.request.post(`${api}/analysis/canvases`, {
      headers,
      data: {
        project_id: projectId,
        name: '四期协同冲突与审核画布',
        note: '用于验证四期协同、三方合并与双人审核',
        definition: initialDefinition,
      },
    })
    expect(canvasRes.ok(), await canvasRes.text()).toBe(true)
    const canvasId = ((await canvasRes.json()) as { id: string }).id

    const reportRes = await page.request.post(`${api}/analysis/reports`, {
      headers,
      data: {
        project_id: projectId,
        title: '四期对外只读经营简报',
        description: '验证外部只读分享默认关闭、显式开启、匿名访问与即时撤销',
        mode: 'static',
        blocks: [
          {
            block_id: 'b_intro',
            block_type: 'text',
            title: '经营摘要',
            content: '<p>本简报展示各区域经营汇总，用于验证第四阶段外部只读分享与即时撤销闭环。</p>',
          },
          {
            block_id: 'b_table',
            block_type: 'canvas_table',
            title: '区域营收汇总表',
            canvas_id: canvasId,
            node_id: 'agg1',
            port: 'output',
          },
        ],
      },
    })
    expect(reportRes.ok(), await reportRes.text()).toBe(true)
    const reportJson = (await reportRes.json()) as { id: string; version: number }
    const reportId = reportJson.id

    const pubRes = await page.request.post(`${api}/analysis/reports/${reportId}/publish`, {
      headers,
      data: { version: reportJson.version, publish_note: '四期封版快照 v1' },
    })
    expect(pubRes.ok(), await pubRes.text()).toBe(true)

    const dashRes = await page.request.post(`${api}/analysis/dashboards`, {
      headers,
      data: {
        project_id: projectId,
        name: '四期只读经营看板',
        description: '用于验证仪表盘审核与外部分享入口',
      },
    })
    expect(dashRes.ok(), await dashRes.text()).toBe(true)

    // 3. 租户分析配额与公平调度总览卡片（/analysis/canvas，P4-06，亮色 + 暗色巡检）
    await page.goto('/analysis/canvas')
    const quotasCard = page.getByTestId('analysis-quotas-card')
    await expect(quotasCard).toBeVisible({ timeout: 15_000 })
    await expect(quotasCard.getByTestId('analysis-fairness-snapshot')).toBeVisible()
    await expect(quotasCard.getByText('外链：默认关闭')).toBeVisible()
    await shot(page, 'p4-hub-quotas-light')

    const themeToggle = page.getByRole('button', { name: /切换.*暗色|暗色模式|深色/ })
    if (await themeToggle.isVisible()) {
      await themeToggle.click()
      await page.waitForTimeout(250)
      await shot(page, 'p4-hub-quotas-dark')
      const lightToggle = page.getByRole('button', { name: /切换.*亮色|亮色模式|浅色/ })
      if (await lightToggle.isVisible()) {
        await lightToggle.click()
        await page.waitForTimeout(200)
      }
    }

    // 4. 画布实时在线协作者、软锁互斥与真实三方冲突合并（P4-05）
    await page.goto(`/analysis/canvas/${canvasId}`)
    await expect(page.getByRole('heading', { name: '四期协同冲突与审核画布' })).toBeVisible({ timeout: 15_000 })
    const presenceBar = page.getByTestId('collab-presence-bar')
    await expect(presenceBar).toBeVisible({ timeout: 15_000 })

    // 选中 agg1 节点 -> 申请软锁 -> 确认已锁 -> 释放软锁
    await page.locator('.react-flow__node[data-id="agg1"]').click()
    await expect(page.getByTestId('collab-acquire-lock-btn')).toBeVisible({ timeout: 10_000 })
    await page.getByTestId('collab-acquire-lock-btn').click()
    await expect(page.getByTestId('collab-self-lock-chip')).toBeVisible({ timeout: 10_000 })
    await page.getByTestId('collab-release-lock-btn').click()
    await expect(page.getByTestId('collab-acquire-lock-btn')).toBeVisible({ timeout: 10_000 })

    // 第二位协作者（员工甲一）在独立浏览器上下文登录并打开同一画布，核验实时协作在线感知
    await loginFirstTime(reviewerPage, r1Username, r1InitialPwd, r1Pwd)
    watchConsoleErrors(reviewerPage, 'reviewer')
    await enterAlphaWorkspace(reviewerPage, alphaCode)
    expect(r1Token).toBeTruthy()
    await reviewerPage.goto(`/analysis/canvas/${canvasId}`)
    await expect(reviewerPage.getByTestId('collab-presence-bar')).toBeVisible({ timeout: 15_000 })

    // 等待双端实时协同均接入 v1 基线
    await expect(page.getByTestId('collab-crdt-status')).toContainText('实时协同已连接', { timeout: 15_000 })
    await expect(reviewerPage.getByTestId('collab-crdt-status')).toContainText('实时协同已连接', { timeout: 15_000 })

    // 制造真实三方冲突：管理员真实断网并基于 v1 本地修改 agg1，同时在线员工甲一在服务端将 agg1 推进到 v2
    allowExpectedConflict409 = true
    allowExpectedOffline = true
    await adminCtx.setOffline(true)
    await expect(page.getByTestId('collab-crdt-status')).toContainText(/重连中|离线暂存/, { timeout: 10_000 })

    const aliasInput = page.getByLabel('节点别名')
    await expect(aliasInput).toBeVisible({ timeout: 10_000 })
    await aliasInput.fill('本地口径汇总')
    await expect(page.getByTestId('collab-crdt-status')).toContainText('离线暂存 · 重连后自动合并', {
      timeout: 10_000,
    })

    const r1Headers = { Authorization: `Bearer ${r1Token}`, 'X-Requested-With': 'XMLHttpRequest' }
    const serverV2Def = {
      ...initialDefinition,
      nodes: initialDefinition.nodes.map((node) => (node.id === 'agg1' ? { ...node, label: '服务端口径汇总' } : node)),
    }
    const serverUpdateRes = await reviewerPage.request.post(`${api}/analysis/canvases`, {
      headers: r1Headers,
      data: {
        id: canvasId,
        project_id: projectId,
        name: '四期协同冲突与审核画布',
        note: '服务端推进至 v2',
        version: 1,
        definition: serverV2Def,
      },
    })
    expect(serverUpdateRes.ok(), await serverUpdateRes.text()).toBe(true)

    // 管理员恢复联网重连：服务端 v2 基线到达后严禁静默覆盖本地未保存修改，必须保留本地值并展示 v2 冲突合并入口
    await adminCtx.setOffline(false)
    const gateAlert = page.getByTestId('announcement-gate-unavailable')
    if (
      await gateAlert
        .waitFor({ state: 'visible', timeout: 2_000 })
        .then(() => true)
        .catch(() => false)
    ) {
      await gateAlert.getByRole('button', { name: '重试' }).click()
      await expect(gateAlert).toBeHidden({ timeout: 10_000 })
    }
    const reconnectBtn = page.getByTestId('collab-crdt-reconnect-btn')
    if (
      await reconnectBtn
        .waitFor({ state: 'visible', timeout: 1_500 })
        .then(() => true)
        .catch(() => false)
    ) {
      await reconnectBtn.click()
    }
    await expect(page.getByTestId('collab-version-drift-banner')).toContainText('v2', { timeout: 15_000 })
    await expect(page.getByTestId('collab-open-merge-btn')).toBeVisible({ timeout: 10_000 })
    await expect(aliasInput).toHaveValue('本地口径汇总')
    allowExpectedOffline = false

    // 打开三方冲突合并弹窗 -> 核验基线 v1 vs 服务端 v2 冲突且 UI 同时保留双方冲突值 -> 选择保留本地 -> 落盘至 v3
    await page.getByTestId('open-conflict-merge-btn').click()
    await expect(page.getByTestId('merge-summary-section')).toBeVisible({ timeout: 15_000 })
    await expect(page.getByTestId('merge-summary-section')).toContainText(/基线 v1\s*vs\s*服务端最新 v2/)
    await expect(page.getByTestId('merge-conflicts-list')).toBeVisible({ timeout: 10_000 })
    const aggConflictItem = page.getByTestId('merge-conflict-item-node:agg1')
    await expect(aggConflictItem).toBeVisible()
    await expect(aggConflictItem).toContainText('本地口径汇总')
    await expect(aggConflictItem).toContainText('服务端口径汇总')
    await page.getByTestId('conflict-use-local-node:agg1').click()
    await shot(page, 'p4-conflict-merge-light')
    await page.getByTestId('merge-apply-submit-btn').click()
    await expect(page.getByText(/三方合并已成功落盘至 v3/).first()).toBeVisible({ timeout: 15_000 })
    allowExpectedConflict409 = false

    // 5. 双人成果审核工作台：管理员发起提审 -> 禁止自审提示 -> 员工甲一审核通过（P4-05）
    await page.getByTestId('open-canvas-review-btn').click()
    await expect(page.getByTestId('review-summary-input')).toBeVisible({ timeout: 15_000 })
    await page.getByTestId('review-summary-input').fill('请复核 v3 区域营收口径与节点配置')
    await page.getByTestId('submit-deliverable-review-btn').click()
    await expect(page.getByTestId('deliverable-review-success')).toBeVisible({ timeout: 15_000 })
    await expect(page.locator('[data-testid^="review-self-constraint-"]').first()).toBeVisible({ timeout: 10_000 })
    await expect(page.locator('[data-testid^="approve-review-btn-"]')).toHaveCount(0)
    await shot(page, 'p4-deliverable-review-light')
    await page.getByRole('button', { name: '关闭', exact: true }).click()

    // 第二人（员工甲一）刷新画布：等待并确认收到的「待审核分析成果」重要通知弹窗，再打开成果审核弹窗填写批注并审核通过
    await reviewerPage.reload()
    const reviewNoticeBtn = reviewerPage.getByRole('button', { name: '我知道了' })
    await expect(reviewNoticeBtn).toBeVisible({ timeout: 15_000 })
    await expect(reviewerPage.getByText(/待审核分析成果/).first()).toBeVisible()
    await reviewNoticeBtn.click()
    await expect(reviewNoticeBtn).toBeHidden({ timeout: 10_000 })
    await expect(reviewerPage.getByTestId('open-canvas-review-btn')).toBeVisible({ timeout: 15_000 })
    await reviewerPage.getByTestId('open-canvas-review-btn').click()
    const approveBtn = reviewerPage.locator('[data-testid^="approve-review-btn-"]').first()
    await expect(approveBtn).toBeVisible({ timeout: 15_000 })
    await reviewerPage.locator('[data-testid^="review-decision-note-"]').first().fill('口径核对无误，同意通过')
    await approveBtn.click()
    await expect(reviewerPage.getByTestId('deliverable-review-success')).toContainText('已标记为审核通过', {
      timeout: 15_000,
    })
    await expect(reviewerPage.locator('[data-testid^="review-status-"]').first()).toContainText('已通过')
    await reviewerPage.getByRole('button', { name: '关闭', exact: true }).click()

    // 6. 外部只读分享全链路：默认关闭阻断 -> 管理员显式开启 -> 生成一次性外链 -> 匿名零租户壳层查看 -> 台账脱敏 -> 即时撤销
    await page.goto('/analysis/reports')
    const adminNoticeBtn = page.getByRole('button', { name: '我知道了' })
    const adminNoticeAppeared = await adminNoticeBtn
      .waitFor({ state: 'visible', timeout: 4_000 })
      .then(() => true)
      .catch(() => false)
    if (adminNoticeAppeared) {
      await adminNoticeBtn.click()
      await expect(adminNoticeBtn).toBeHidden({ timeout: 10_000 })
    }
    await expect(page.getByText('四期对外只读经营简报').first()).toBeVisible({ timeout: 15_000 })
    await page.getByText('四期对外只读经营简报').first().click()
    const openReportShareBtn = page.getByTestId('open-report-share-btn')
    await expect(openReportShareBtn).toBeEnabled({ timeout: 10_000 })
    await openReportShareBtn.click()
    await expect(page.getByTestId('external-sharing-disabled-banner')).toBeVisible({ timeout: 15_000 })
    await expect(page.getByTestId('create-share-link-btn')).toBeDisabled()
    await shot(page, 'p4-external-share-disabled-light')
    await page.getByRole('button', { name: '关闭', exact: true }).click()

    // 租户管理员在系统设置显式开启 analysis.external_sharing_modes = "link,embed"
    const settingsRes = await page.request.get(`${api}/settings`, { headers })
    expect(settingsRes.ok(), await settingsRes.text()).toBe(true)
    const settingsVer = ((await settingsRes.json()) as { config_version: number }).config_version
    const enableShareRes = await page.request.put(`${api}/settings`, {
      headers,
      data: {
        expected_version: settingsVer,
        changes: [
          {
            key: 'analysis.external_sharing_modes',
            action: 'set',
            value: 'link,embed',
          },
        ],
      },
    })
    expect(enableShareRes.ok(), await enableShareRes.text()).toBe(true)

    // 重新打开外部分享弹窗并刷新配额 -> 创建只读外链 -> 读取一次性明文外链地址
    await openReportShareBtn.click()
    await page.getByRole('button', { name: '刷新外链清单' }).click()
    await expect(page.getByTestId('external-sharing-disabled-banner')).toBeHidden({ timeout: 10_000 })
    await expect(page.getByTestId('create-share-link-btn')).toBeEnabled({ timeout: 10_000 })
    await page.getByTestId('share-title-input').fill('管理层月度只读外链')
    await page.getByTestId('create-share-link-btn').click()

    await expect(page.getByTestId('share-link-once-card')).toBeVisible({ timeout: 15_000 })
    const fullShareUrl = (await page.getByTestId('share-link-full-url').textContent())?.trim() ?? ''
    expect(fullShareUrl).toContain(`/share/${alphaCode}/`)
    const shareToken = fullShareUrl.split('/').pop() ?? ''
    expect(shareToken.length).toBeGreaterThan(16)
    await shot(page, 'p4-external-share-created-light')

    // 匿名零登录态浏览器上下文访问公开只读外链页（零租户侧栏/顶栏，含亮色/暗色/1080px 视觉巡检）
    await anonPage.goto(fullShareUrl)
    await expect(anonPage.getByTestId('public-share-viewer-page')).toBeVisible({ timeout: 15_000 })
    await expect(anonPage.getByTestId('public-share-header')).toContainText('管理层月度只读外链')
    await expect(anonPage.getByTestId('public-report-blocks-section')).toContainText('华东')
    await expect(anonPage.getByTestId('public-report-blocks-section')).toContainText('华南')
    await expect(anonPage.getByTestId('tenant-header-name')).toHaveCount(0)
    await expect(anonPage.locator('nav[aria-label="租户工作区导航"]')).toHaveCount(0)
    await shot(anonPage, 'p4-public-share-light')

    await anonPage.evaluate(() => {
      document.documentElement.classList.add('dark')
      document.documentElement.dataset.theme = 'dark'
    })
    await anonPage.waitForTimeout(200)
    await shot(anonPage, 'p4-public-share-dark')
    await anonPage.evaluate(() => {
      document.documentElement.classList.remove('dark')
      document.documentElement.dataset.theme = 'light'
    })
    await anonPage.setViewportSize({ width: 1080, height: 800 })
    await anonPage.waitForTimeout(200)
    await shot(anonPage, 'p4-public-share-narrow-1080')
    await anonPage.setViewportSize({ width: 1440, height: 900 })

    // 回到管理端外链弹窗：刷新查看访问台账（验证无明文令牌）-> 点击即时撤销
    await page.getByRole('button', { name: '刷新外链清单' }).click()
    const logsBtn = page.locator('[data-testid^="toggle-access-logs-btn-"]').first()
    await expect(logsBtn).toBeVisible({ timeout: 10_000 })
    await logsBtn.click()
    const logsPanel = page.locator('[data-testid^="share-access-logs-panel-"]').first()
    await expect(logsPanel).toBeVisible({ timeout: 10_000 })
    await expect(logsPanel).toContainText(/允许访问|allowed/)
    const logsText = (await logsPanel.textContent()) ?? ''
    expect(logsText).not.toContain(shareToken)

    const revokeBtn = page.locator('[data-testid^="revoke-share-link-btn-"]').first()
    await expect(revokeBtn).toBeVisible()
    await revokeBtn.click()
    await expect(page.getByTestId('external-share-success')).toContainText('已即时撤销外链', { timeout: 15_000 })
    await expect(page.getByText('已撤销').first()).toBeVisible()
    await page.getByRole('button', { name: '关闭', exact: true }).click()

    // 匿名端刷新外链页：立即呈现安全失效提示卡片
    allowExpectedRevoked404 = true
    await anonPage.reload()
    await expect(anonPage.getByTestId('public-share-error-card')).toBeVisible({ timeout: 15_000 })
    await expect(anonPage.getByTestId('public-share-error-card')).toContainText('分享链接不存在或已失效')
    await shot(anonPage, 'p4-public-share-revoked-light')
    allowExpectedRevoked404 = false

    // 7. 仪表盘页审核与外部分享入口可达性快速核验
    await page.goto('/analysis/dashboards')
    await expect(page.getByText('四期只读经营看板').first()).toBeVisible({ timeout: 15_000 })
    await page.getByText('四期只读经营看板').first().click()
    await expect(page.getByTestId('open-dashboard-review-btn')).toBeVisible({ timeout: 10_000 })
    await expect(page.getByTestId('open-dashboard-share-btn')).toBeVisible({ timeout: 10_000 })

    expect(errors).toEqual([])
  } finally {
    await anonCtx.close()
    await reviewerCtx.close()
    await adminCtx.close()
    await env.stop()
  }
})
