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

async function renameNodeViaEditor(page: Page, nodeId: string, nextLabel: string): Promise<void> {
  const card = page.getByTestId(`canvas-node-card-${nodeId}`)
  await expect(card).toBeVisible({ timeout: 15_000 })
  await card.dblclick()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toBeVisible({ timeout: 10_000 })
  const labelInput = dialog.getByLabel('节点别名')
  await expect(labelInput).toBeVisible({ timeout: 10_000 })
  await labelInput.fill(nextLabel)
  await dialog.getByRole('button', { name: '应用' }).click()
  await expect(dialog).toBeHidden({ timeout: 10_000 })
  await expect(card).toContainText(nextLabel, { timeout: 10_000 })
}

test('BL-032C 画布实时无锁多人协同、多光标感知、离线重连合并、基线推进与实时撤权全链路', async ({
  browser,
}, testInfo) => {
  test.setTimeout(300_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_bl032c', startWorker: true })

  const ownerCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const editorCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })

  const pageA = await ownerCtx.newPage()
  const pageB = await editorCtx.newPage()
  pageA.setDefaultTimeout(25_000)
  pageB.setDefaultTimeout(25_000)

  const errors: string[] = []
  let allowOfflineOrRevokedErrorsB = false

  const attachWatchers = (target: Page, label: 'owner' | 'editor') => {
    target.on('pageerror', (err) => {
      errors.push(`[${label}] pageerror: ${err.message}`)
    })
    target.on('console', (msg) => {
      if (msg.type() !== 'error') return
      const text = msg.text()
      if (
        label === 'editor' &&
        allowOfflineOrRevokedErrorsB &&
        (text.includes('ERR_INTERNET_DISCONNECTED') ||
          text.includes('Failed to fetch') ||
          text.includes('WebSocket') ||
          text.includes('403') ||
          text.includes('404') ||
          text.includes('Failed to load resource'))
      ) {
        return
      }
      errors.push(`[${label}] console.error: ${text}`)
    })
  }

  const externalShotDir = process.env.BL032C_SHOT_DIR?.trim()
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
    const alphaCode = `e2e_bl32c_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_bl32c_b_${id}` })
    const adminPwd = `Test!Bl32A#${id}`
    const r1Username = 'golden_r1'
    const r1InitialPwd = seed.initialPasswords[r1Username]
    expect(r1InitialPwd).toBeTruthy()
    const r1Pwd = `Test!Bl32B#${id}`

    let ownerToken = ''
    pageA.on('response', async (resp) => {
      if (resp.url().endsWith('/api/v1/session/tenant') && resp.status() === 200) {
        try {
          const body = (await resp.json()) as { access_token?: string }
          if (body.access_token) ownerToken = body.access_token
        } catch {
          // ignore
        }
      }
    })

    // 1. 双账号独立上下文登录并进入同一租户 Alpha
    await loginFirstTime(pageA, seed.adminUsername, seed.initialPasswords[seed.adminUsername], adminPwd)
    await enterAlphaWorkspace(pageA, alphaCode)
    attachWatchers(pageA, 'owner')
    expect(ownerToken).toBeTruthy()

    const api = `${env.backendURL}/api/v1/tenant`
    const headers = { Authorization: `Bearer ${ownerToken}`, 'X-Requested-With': 'XMLHttpRequest' }

    const meRes = await pageA.request.get(`${env.backendURL}/api/v1/session/me`, { headers })
    expect(meRes.ok(), await meRes.text()).toBe(true)
    const adminEmpId = ((await meRes.json()) as { employee?: { employee_id?: string } }).employee?.employee_id
    if (!adminEmpId) {
      throw new Error('未能解析管理员员工编号')
    }

    const empListRes = await pageA.request.get(`${api}/users/employees?page=1&page_size=50`, { headers })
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

    const roleRes = await pageA.request.post(`${api}/roles`, {
      headers,
      data: {
        code: `bl32c_editor_${id}`,
        name: '实时协同画布编辑员',
        permission_codes: [
          'analysis:canvas:read',
          'analysis:canvas:manage',
          'analysis:canvas:execute',
          'analysis:dataset:read',
          'analysis:dataset:manage',
          'user:employee:read',
        ],
        data_scope: { type: 'all' },
      },
    })
    expect(roleRes.ok(), await roleRes.text()).toBe(true)
    const roleId = ((await roleRes.json()) as { role_id: string }).role_id

    const assignRes = await pageA.request.post(`${api}/roles/assignments`, {
      headers,
      data: { employee_id: r1EmpId, role_id: roleId, department_id: r1DeptId },
    })
    expect(assignRes.ok(), await assignRes.text()).toBe(true)

    const projRes = await pageA.request.post(`${api}/analysis/projects`, {
      headers,
      data: {
        name: '实时多人协同测试项目',
        description: 'BL-032C 真实双浏览器上下文协同验证',
        members: [{ grantee_type: 'employee', grantee_id: r1EmpId, role: 'editor' }],
      },
    })
    expect(projRes.ok(), await projRes.text()).toBe(true)
    const projectId = ((await projRes.json()) as { id: string }).id

    const csvData = Buffer.from('region,sales\n华东,3200\n华南,2410\n华北,1960\n', 'utf-8').toString('base64')
    const dsRes = await pageA.request.post(`${api}/analysis/datasets/file`, {
      headers,
      data: {
        project_id: projectId,
        name: '实时协同区域销售',
        original_filename: 'collab_sales.csv',
        batch_label: '初始批次',
        xlsx: csvData,
        sheet: 'CSV',
        file_format: 'csv',
        selected_columns: [
          { index: 1, name: 'region', kind: 'dimension' },
          { index: 2, name: 'sales', kind: 'measure' },
        ],
      },
    })
    expect(dsRes.ok(), await dsRes.text()).toBe(true)
    const datasetId = ((await dsRes.json()) as { id: string }).id

    const polRes = await pageA.request.put(`${api}/analysis/datasets/${datasetId}/policies`, {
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

    const canvasRes = await pageA.request.post(`${api}/analysis/canvases`, {
      headers,
      data: {
        project_id: projectId,
        name: 'BL032C 实时多人协同画布',
        definition: {
          schema_version: 2,
          nodes: [
            {
              id: 'src_1',
              type: 'dataset',
              config_version: 1,
              label: '区域销售源',
              config: { dataset_id: datasetId },
            },
            {
              id: 'flt_1',
              type: 'filter',
              config_version: 1,
              label: '默认筛选节点',
              config: { column: 'region', op: 'eq', value: '华东' },
            },
          ],
          edges: [
            {
              id: 'e_src_flt',
              source: 'src_1',
              source_port: 'output',
              target: 'flt_1',
              target_port: 'main',
              ordinal: 0,
            },
          ],
          positions: {
            src_1: { x: 80, y: 120 },
            flt_1: { x: 420, y: 120 },
          },
        },
      },
    })
    expect(canvasRes.ok(), await canvasRes.text()).toBe(true)
    const canvasId = ((await canvasRes.json()) as { id: string }).id

    // 协作者 B 登录
    await loginFirstTime(pageB, r1Username, r1InitialPwd, r1Pwd)
    await enterAlphaWorkspace(pageB, alphaCode)
    attachWatchers(pageB, 'editor')

    // 2. 双端同时打开同一画布 -> 均显示「实时协同已连接」且立即互相可见
    await pageA.goto(`/analysis/canvas/${canvasId}`)
    await pageB.goto(`/analysis/canvas/${canvasId}`)

    await expect(pageA.getByTestId('collab-crdt-status')).toHaveText('实时协同已连接', { timeout: 20_000 })
    await expect(pageB.getByTestId('collab-crdt-status')).toHaveText('实时协同已连接', { timeout: 20_000 })
    await expect(pageA.getByTestId(`collab-member-${r1EmpId}`)).toBeVisible({ timeout: 15_000 })

    // 3. 多光标与节点选中感知：协作者 B 选中 flt_1 并移动鼠标至画布 -> Owner A 看到远端光标与节点协同角标
    const fltCardB = pageB.getByTestId('canvas-node-card-flt_1')
    await expect(fltCardB).toBeVisible({ timeout: 15_000 })
    await fltCardB.click()
    const boxB = await fltCardB.boundingBox()
    if (!boxB) {
      throw new Error('未能获取目标节点边界框')
    }
    await pageB.mouse.move(boxB.x + 40, boxB.y + 20)
    await pageB.mouse.move(boxB.x + 65, boxB.y + 35)

    await expect(pageA.getByTestId(`collab-cursor-${r1EmpId}`)).toBeVisible({ timeout: 10_000 })
    await expect(pageA.getByTestId('canvas-node-collab-badge-flt_1')).toBeVisible({ timeout: 10_000 })

    // /interface-review 多视口与亮暗模式截图（1440 light / 1440 dark / 1024 dark）
    await shot(pageA, 'bl032c-collab-1440-light')
    await pageA.evaluate(() => {
      document.documentElement.classList.add('dark')
      document.documentElement.setAttribute('data-theme', 'dark')
    })
    await shot(pageA, 'bl032c-collab-1440-dark')
    await pageA.setViewportSize({ width: 1024, height: 768 })
    await expect
      .poll(async () => (await pageA.getByTestId('collab-presence-bar').boundingBox())?.width ?? 0, { timeout: 5_000 })
      .toBeGreaterThan(500)
    await expect
      .poll(
        async () => pageA.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
        { timeout: 5_000 },
      )
      .toBeLessThanOrEqual(2)
    await shot(pageA, 'bl032c-collab-1024-dark')
    // 恢复 1440 light
    await pageA.setViewportSize({ width: 1440, height: 900 })
    await pageA.evaluate(() => {
      document.documentElement.classList.remove('dark')
      document.documentElement.removeAttribute('data-theme')
    })

    // 4. 无锁实时双向协同编辑：A 改 src_1 名称、B 改 flt_1 名称，双方无需刷新即收敛
    await renameNodeViaEditor(pageA, 'src_1', '华东主数据源')
    await expect(pageB.getByTestId('canvas-node-card-src_1')).toContainText('华东主数据源', { timeout: 15_000 })

    await renameNodeViaEditor(pageB, 'flt_1', '华东精选筛选')
    await expect(pageA.getByTestId('canvas-node-card-flt_1')).toContainText('华东精选筛选', { timeout: 15_000 })

    // 5. 离线编辑 -> 恢复联网后 CRDT 自动合并至远端
    allowOfflineOrRevokedErrorsB = true
    await editorCtx.setOffline(true)
    await expect(pageB.getByTestId('collab-crdt-status')).toContainText(/重连中|离线暂存/, { timeout: 20_000 })
    await renameNodeViaEditor(pageB, 'flt_1', '离线重连合并筛选')
    await expect(pageB.getByTestId('collab-crdt-status')).toHaveText('离线暂存 · 重连后自动合并', { timeout: 10_000 })

    await editorCtx.setOffline(false)
    // 断网期间若强制公告门禁暂停了工作区请求，恢复联网后先点击门禁「重试」恢复业务请求，再验证协同自动重连合并
    const gateAlert = pageB.getByTestId('announcement-gate-unavailable')
    if (
      await gateAlert
        .waitFor({ state: 'visible', timeout: 2_000 })
        .then(() => true)
        .catch(() => false)
    ) {
      await gateAlert.getByRole('button', { name: '重试' }).click()
      await expect(gateAlert).toBeHidden({ timeout: 10_000 })
    }
    const reconnectBtn = pageB.getByTestId('collab-crdt-reconnect-btn')
    if (
      await reconnectBtn
        .waitFor({ state: 'visible', timeout: 1_500 })
        .then(() => true)
        .catch(() => false)
    ) {
      await reconnectBtn.click()
    }
    await expect(pageB.getByTestId('collab-crdt-status')).toHaveText('实时协同已连接', { timeout: 20_000 })
    await expect(pageA.getByTestId('canvas-node-card-flt_1')).toContainText('离线重连合并筛选', { timeout: 15_000 })
    allowOfflineOrRevokedErrorsB = false

    // 6. 正式保存基线推进（v1 -> v2）：Owner A 正式保存，Collaborator B 无缝同步至 v2
    await pageA.getByRole('button', { name: '保存画布', exact: true }).click()
    const saveDialog = pageA.getByRole('dialog')
    await expect(saveDialog).toBeVisible({ timeout: 10_000 })
    await saveDialog.getByRole('button', { name: '保存', exact: true }).click()
    await expect(saveDialog).toBeHidden({ timeout: 15_000 })
    await expect(pageB.getByTestId('canvas-node-card-flt_1')).toContainText('离线重连合并筛选', { timeout: 10_000 })
    await expect(pageB.getByTestId('collab-version-drift-banner')).toHaveCount(0)

    // 7. 实时撤权：Owner A 移除协作者 B 项目成员资格 -> 协作者 B 秒级收到撤权通知并停止重连
    allowOfflineOrRevokedErrorsB = true
    const removeMemberRes = await pageA.request.put(`${api}/analysis/projects/${projectId}/members`, {
      headers,
      data: { version: 1, members: [] },
    })
    expect(removeMemberRes.ok(), await removeMemberRes.text()).toBe(true)

    await expect(pageB.getByTestId('collab-crdt-status')).toHaveText('协同权限已撤销', { timeout: 15_000 })
    await expect(pageB.getByTestId('collab-crdt-revoked-alert')).toBeVisible({ timeout: 10_000 })

    expect(errors).toEqual([])
  } finally {
    await ownerCtx.close()
    await editorCtx.close()
    await env.stop()
  }
})
