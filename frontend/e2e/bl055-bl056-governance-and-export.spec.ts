import { randomBytes } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { startFullstackEnv } from './support/fullstack-harness'
import { clickSidebarMenuLink, selectProOptionByText } from './support/ui-helpers'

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

test('BL-055 与 BL-056：普通创作者隔离、真实 can_download 过期/撤权清屏、租户管理员独立资产治理与受控移交', async ({
  browser,
}, testInfo) => {
  test.setTimeout(360_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_bl056', startWorker: true })
  const adminCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const liCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const zhaoCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const adminPage = await adminCtx.newPage()
  const liPage = await liCtx.newPage()
  const zhaoPage = await zhaoCtx.newPage()
  adminPage.setDefaultTimeout(25_000)
  liPage.setDefaultTimeout(25_000)
  zhaoPage.setDefaultTimeout(25_000)

  const errors: string[] = []
  const attachErrorWatchers = (p: import('@playwright/test').Page, label: string) => {
    p.on('pageerror', (e) => errors.push(`${label} pageerror: ${e.message}`))
    p.on('console', (m) => {
      if (m.type() === 'error') errors.push(`${label} console.error: ${m.text()}`)
    })
  }

  const shot = async (page: import('@playwright/test').Page, name: string) => {
    await page.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true, animations: 'disabled' })
  }

  try {
    const id = randomBytes(3).toString('hex')
    const alphaCode = `e2e_g_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_g_b_${id}` })
    const adminPwd = `Test!Adm26#${id}`
    const liPwd = `Test!Li26#${id}`
    const zhaoPwd = `Test!Zh26#${id}`

    let adminToken = ''
    let liToken = ''
    adminPage.on('response', async (resp) => {
      if (resp.url().endsWith('/api/v1/session/tenant') && resp.status() === 200) {
        try {
          const body = (await resp.json()) as { access_token?: string }
          if (body.access_token) adminToken = body.access_token
        } catch {
          // ignore
        }
      }
    })
    liPage.on('response', async (resp) => {
      if (resp.url().endsWith('/api/v1/session/tenant') && resp.status() === 200) {
        try {
          const body = (await resp.json()) as { access_token?: string }
          if (body.access_token) liToken = body.access_token
        } catch {
          // ignore
        }
      }
    })

    // 1. 真实内置 tenant_admin 登录并为李华、赵磊授予同级普通创作者角色（赵磊额外带 role:role:update 但非内置 tenant_admin）
    await loginAndEnterAlpha(
      adminPage,
      seed.adminUsername,
      seed.initialPasswords[seed.adminUsername],
      adminPwd,
      alphaCode,
    )
    attachErrorWatchers(adminPage, 'admin')
    expect(adminToken).toBeTruthy()

    const api = `${env.backendURL}/api/v1/tenant`
    const adminHeaders = { Authorization: `Bearer ${adminToken}`, 'X-Requested-With': 'XMLHttpRequest' }

    const empRes = await adminPage.request.get(`${api}/users/employees?page=1&page_size=50`, {
      headers: adminHeaders,
    })
    expect(empRes.ok(), await empRes.text()).toBe(true)
    const empItems = (
      (await empRes.json()) as {
        items: Array<{
          employee_id: string
          employee_no: string
          primary_department: { department_id: string }
        }>
      }
    ).items
    const liEmp = empItems.find((e) => e.employee_no === 'SUBJ_LH')
    const zhaoEmp = empItems.find((e) => e.employee_no === 'SUBJ_ZL')
    if (!liEmp || !zhaoEmp) {
      throw new Error('黄金样表中未找到 SUBJ_LH 或 SUBJ_ZL 员工')
    }

    const creatorRoleRes = await adminPage.request.post(`${api}/roles`, {
      headers: adminHeaders,
      data: {
        code: `creator_mgr_${id}`,
        name: '普通分析创作者',
        permission_codes: [
          'analysis:dataset:read',
          'analysis:dataset:manage',
          'analysis:canvas:read',
          'analysis:canvas:manage',
          'analysis:canvas:execute',
          'role:role:update',
        ],
        data_scope: { type: 'all' },
        field_policies: [],
      },
    })
    expect(creatorRoleRes.status(), await creatorRoleRes.text()).toBe(201)
    const creatorRoleId = ((await creatorRoleRes.json()) as { role_id: string }).role_id

    for (const emp of [liEmp, zhaoEmp]) {
      const assignRes = await adminPage.request.post(`${api}/roles/assignments`, {
        headers: adminHeaders,
        data: {
          employee_id: emp.employee_id,
          role_id: creatorRoleId,
          department_id: emp.primary_department.department_id,
        },
      })
      expect(assignRes.status(), await assignRes.text()).toBe(201)
    }

    // 2. 李华登录，创建私有独立文件集（2 批，含哨兵列 secret_margin_col）与私有独立画布
    await loginAndEnterAlpha(liPage, 'li_hua', seed.initialPasswords.li_hua, liPwd, alphaCode)
    attachErrorWatchers(liPage, 'li')
    expect(liToken).toBeTruthy()
    const liHeaders = { Authorization: `Bearer ${liToken}`, 'X-Requested-With': 'XMLHttpRequest' }

    const secretCol = 'secret_margin_col'
    const fileDsName = '李华私有独立文件集'
    const canvasName = '李华私有独立画布'
    const csvB1 = `region,${secretCol}\neast,120\nwest,80\n`
    const csvB2 = `region,${secretCol}\neast,50\n`

    const dsRes = await liPage.request.post(`${api}/analysis/datasets/file`, {
      headers: liHeaders,
      data: {
        name: fileDsName,
        original_filename: 'li_private_b1.csv',
        batch_label: '批次 1',
        xlsx: Buffer.from(csvB1, 'utf-8').toString('base64'),
        sheet: 'CSV',
        file_format: 'csv',
        selected_columns: [
          { index: 1, name: 'region', kind: 'dimension' },
          { index: 2, name: secretCol, kind: 'measure' },
        ],
        policies: [
          {
            project_id: null,
            grantee_type: 'employee',
            grantee_id: liEmp.employee_id,
            effect: 'allow',
            row_scope_mode: 'all_rows',
            row_scope_config: {},
            field_policies: {},
            allowed_operations: ['read', 'run', 'edit', 'combine', 'export'],
            model_access_level: 'summary',
          },
        ],
      },
    })
    expect(dsRes.ok(), await dsRes.text()).toBe(true)
    const fileDsId = ((await dsRes.json()) as { id: string }).id

    const b2Res = await liPage.request.post(`${api}/analysis/datasets/${fileDsId}/batches`, {
      headers: liHeaders,
      data: {
        expected_version: 1,
        original_filename: 'li_private_b2.csv',
        batch_label: '批次 2',
        xlsx: Buffer.from(csvB2, 'utf-8').toString('base64'),
        sheet: 'CSV',
        file_format: 'csv',
        selected_columns: [
          { index: 1, name: 'region', kind: 'dimension' },
          { index: 2, name: secretCol, kind: 'measure' },
        ],
      },
    })
    expect(b2Res.ok(), await b2Res.text()).toBe(true)
    const batch2Id = ((await b2Res.json()) as { batch_id: string }).batch_id

    const cvRes = await liPage.request.post(`${api}/analysis/canvases`, {
      headers: liHeaders,
      data: {
        name: canvasName,
        definition: {
          schema_version: 2,
          nodes: [
            { id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: fileDsId } },
            {
              id: 'agg',
              type: 'aggregate',
              config_version: 1,
              config: {
                groups: ['region'],
                measures: [{ column: secretCol, op: 'sum', alias: 'total_margin' }],
              },
            },
          ],
          edges: [
            {
              id: 'e1',
              source: 'src',
              source_port: 'output',
              target: 'agg',
              target_port: 'main',
              ordinal: 0,
            },
          ],
        },
      },
    })
    expect(cvRes.ok(), await cvRes.text()).toBe(true)
    const canvasId = ((await cvRes.json()) as { id: string }).id

    // 3. 普通创作者赵磊登录（持有 ANALYSIS_*_MANAGE + ROLE_ROLE_UPDATE，但非内置 tenant_admin）：
    //    在数据集页与画布中心页均不可见「独立资产治理」入口，且看不到李华的私有独立资产
    await loginAndEnterAlpha(zhaoPage, 'zhao_lei', seed.initialPasswords.zhao_lei, zhaoPwd, alphaCode)
    attachErrorWatchers(zhaoPage, 'zhao')

    await clickSidebarMenuLink(zhaoPage, '租户工作区导航', '数据分析', '数据集')
    await expect(zhaoPage.getByRole('button', { name: '新建数据集', exact: true })).toBeVisible({ timeout: 15000 })
    await expect(zhaoPage.getByTestId('open-standalone-governance-btn')).toHaveCount(0)
    await expect(zhaoPage.getByRole('row').filter({ hasText: fileDsName })).toHaveCount(0)

    await clickSidebarMenuLink(zhaoPage, '租户工作区导航', '数据分析', '分析画布')
    await expect(zhaoPage.getByRole('group', { name: '工作区入口' })).toBeVisible({ timeout: 15000 })
    await expect(zhaoPage.getByTestId('open-standalone-governance-btn')).toHaveCount(0)
    await expect(zhaoPage.getByText(canvasName)).toHaveCount(0)

    // 4. 李华显式共享画布（view+run+export）并为赵磊配置数据集策略（read+run+export，无 edit），发起一笔正式 CSV 导出
    const polGet1 = await liPage.request.get(`${api}/analysis/datasets/${fileDsId}/policies`, { headers: liHeaders })
    expect(polGet1.ok(), await polGet1.text()).toBe(true)
    const polVer1 = ((await polGet1.json()) as { version: number }).version

    const polPut1 = await liPage.request.put(`${api}/analysis/datasets/${fileDsId}/policies`, {
      headers: liHeaders,
      data: {
        version: polVer1,
        policies: [
          {
            project_id: null,
            grantee_type: 'employee',
            grantee_id: liEmp.employee_id,
            effect: 'allow',
            row_scope_mode: 'all_rows',
            row_scope_config: {},
            field_policies: {},
            allowed_operations: ['read', 'run', 'edit', 'combine', 'export'],
            model_access_level: 'summary',
          },
          {
            project_id: null,
            grantee_type: 'employee',
            grantee_id: zhaoEmp.employee_id,
            effect: 'allow',
            row_scope_mode: 'all_rows',
            row_scope_config: {},
            field_policies: {},
            allowed_operations: ['read', 'run', 'export'],
            model_access_level: 'summary',
          },
        ],
      },
    })
    expect(polPut1.ok(), await polPut1.text()).toBe(true)

    const sharePut = await liPage.request.put(`${api}/analysis/internal-shares/canvas/${canvasId}`, {
      headers: liHeaders,
      data: {
        expected_version: 1,
        items: [
          {
            grantee_type: 'employee',
            grantee_id: zhaoEmp.employee_id,
            can_view: true,
            can_interact: true,
            can_run: true,
            can_edit: false,
            can_export: true,
            can_reshare: false,
          },
        ],
      },
    })
    expect(sharePut.ok(), await sharePut.text()).toBe(true)

    const expCreate = await liPage.request.post(`${api}/analysis/canvases/${canvasId}/exports`, {
      headers: liHeaders,
      data: { version: 2, node_id: 'agg', port: 'output', export_format: 'csv' },
    })
    expect(expCreate.ok(), await expCreate.text()).toBe(true)
    const createdExport = (await expCreate.json()) as { file_name: string; result_sha256: string }

    // 赵磊在数据集页可见获授的「李华私有独立文件集」，但因为非所有者且无 edit，不展示「五级授权」与「删除」按钮
    await clickSidebarMenuLink(zhaoPage, '租户工作区导航', '数据分析', '数据集')
    const zhaoDsRowBefore = zhaoPage.getByRole('row').filter({ hasText: fileDsName })
    await expect(zhaoDsRowBefore).toBeVisible({ timeout: 15000 })
    await expect(zhaoDsRowBefore.getByRole('button', { name: '五级授权' })).toHaveCount(0)
    await expect(zhaoDsRowBefore.getByRole('button', { name: '删除' })).toHaveCount(0)

    // 5. BL-055 真实浏览器验证：非发起人赵磊打开共享画布导出弹窗 ->
    //    (a) 初始 can_download=true，可下载且复核一致；
    //    (b) 李华删批递增 input_version 后刷新 -> 真实 can_download=false，禁用下载并展示过期提示，重算复核报「源数据已变化」；
    //    (c) 李华撤销赵磊数据集 export 权（保留 read+run）后刷新 -> 列表返回 []，敏感文件名与 SHA-256 彻底清屏！
    await zhaoPage.goto(`/analysis/canvas/${canvasId}`)
    await expect(zhaoPage.getByRole('button', { name: '运行画布', exact: true })).toBeVisible({ timeout: 20000 })
    await zhaoPage.getByRole('button', { name: '运行画布', exact: true }).click()
    const resultRegion = zhaoPage.getByRole('region', { name: '节点结果' })
    await expect(resultRegion).toContainText('east', { timeout: 20000 })

    await zhaoPage.getByRole('button', { name: /导出节点.*分析结果/ }).click()
    const zhaoDialog = zhaoPage.getByRole('dialog')
    await expect(zhaoDialog).toContainText('导出分析结果')
    await expect(zhaoDialog.getByTestId('export-evidence-panel')).toBeVisible({ timeout: 15000 })
    await expect(zhaoDialog.getByTestId('evidence-result-sha256')).toHaveText(createdExport.result_sha256)
    await expect(zhaoDialog.getByTestId('download-analysis-export-btn')).toBeEnabled()

    await zhaoDialog.getByTestId('verify-analysis-export-btn').click()
    await expect(zhaoDialog.getByTestId('verify-status-chip')).toHaveText('复核一致', { timeout: 20000 })

    // 李华删除第 2 批（真实递增 input_version）
    const curDsForDel = await liPage.request.get(`${api}/analysis/datasets/${fileDsId}/policies`, {
      headers: liHeaders,
    })
    expect(curDsForDel.ok(), await curDsForDel.text()).toBe(true)
    const curDsVer = ((await curDsForDel.json()) as { version: number }).version
    const delBatchRes = await liPage.request.delete(
      `${api}/analysis/datasets/${fileDsId}/batches/${batch2Id}?version=${String(curDsVer)}`,
      {
        headers: liHeaders,
      },
    )
    expect(delBatchRes.ok(), await delBatchRes.text()).toBe(true)

    await zhaoDialog.getByRole('button', { name: '刷新', exact: true }).click()
    await expect(zhaoDialog.getByTestId('export-stale-download-notice')).toBeVisible({ timeout: 15000 })
    await expect(zhaoDialog.getByText('来源已变')).toBeVisible()
    await expect(zhaoDialog.getByTestId('download-analysis-export-btn')).toBeDisabled()
    await expect(zhaoDialog.getByTestId('verify-analysis-export-btn')).toBeEnabled()
    await zhaoDialog.getByTestId('verify-analysis-export-btn').click()
    await expect(zhaoDialog.getByTestId('verify-status-chip')).toHaveText('源数据已变化', { timeout: 20000 })
    await shot(zhaoPage, 'BL055-来源已变禁用下载但可复核')

    // 李华撤销赵磊数据集 export 权限（保留 read+run）-> 赵磊刷新导出记录后立即清空敏感详情
    const polGet2 = await liPage.request.get(`${api}/analysis/datasets/${fileDsId}/policies`, { headers: liHeaders })
    expect(polGet2.ok(), await polGet2.text()).toBe(true)
    const polVer2 = ((await polGet2.json()) as { version: number }).version
    const polPut2 = await liPage.request.put(`${api}/analysis/datasets/${fileDsId}/policies`, {
      headers: liHeaders,
      data: {
        version: polVer2,
        policies: [
          {
            project_id: null,
            grantee_type: 'employee',
            grantee_id: liEmp.employee_id,
            effect: 'allow',
            row_scope_mode: 'all_rows',
            row_scope_config: {},
            field_policies: {},
            allowed_operations: ['read', 'run', 'edit', 'combine', 'export'],
            model_access_level: 'summary',
          },
          {
            project_id: null,
            grantee_type: 'employee',
            grantee_id: zhaoEmp.employee_id,
            effect: 'allow',
            row_scope_mode: 'all_rows',
            row_scope_config: {},
            field_policies: {},
            allowed_operations: ['read', 'run'],
            model_access_level: 'summary',
          },
        ],
      },
    })
    expect(polPut2.ok(), await polPut2.text()).toBe(true)

    await zhaoDialog.getByRole('button', { name: '刷新', exact: true }).click()
    await expect(zhaoDialog.getByTestId('export-evidence-panel')).toHaveCount(0, { timeout: 15000 })
    await expect(zhaoDialog.getByTestId('export-verify-result')).toHaveCount(0)
    await expect(zhaoDialog).not.toContainText(createdExport.file_name)
    await expect(zhaoDialog).not.toContainText(createdExport.result_sha256)
    await zhaoDialog.getByRole('button', { name: '关闭', exact: true }).click()

    // 6. BL-056 真实租户管理员操作独立资产治理清单与受控移交弹窗（含亮暗模式与窄屏溢出检查）
    await clickSidebarMenuLink(adminPage, '租户工作区导航', '数据分析', '数据集')
    const openGovBtn = adminPage.getByTestId('open-standalone-governance-btn')
    await expect(openGovBtn).toBeVisible({ timeout: 15000 })
    await openGovBtn.click()

    const govModal = adminPage.getByTestId('standalone-governance-modal')
    await expect(govModal).toBeVisible({ timeout: 15000 })
    await expect(govModal).toContainText(fileDsName)
    // 治理清单仅展示安全元数据，绝不泄露私有列名
    await expect(govModal).not.toContainText(secretCol)

    // 切换到「画布 / 仪表盘 / 报告」标签验证能看到私有独立画布元数据
    await govModal.getByRole('tab', { name: '画布 / 仪表盘 / 报告' }).click()
    await expect(govModal).toContainText(canvasName, { timeout: 15000 })
    await expect(govModal).not.toContainText(secretCol)

    // 切回「独立数据集」并打开受控移交面板，核对策略保留警示、亮暗双主题与窄屏无溢出
    await govModal.getByRole('tab', { name: '独立数据集' }).click()
    await expect(govModal.getByTestId(`governance-transfer-btn-${fileDsId}`)).toBeVisible({ timeout: 15000 })
    await govModal.getByTestId(`governance-transfer-btn-${fileDsId}`).click()

    const policyNotice = govModal.getByTestId('governance-transfer-policy-notice')
    await expect(policyNotice).toBeVisible()
    await expect(policyNotice).toContainText('旧有访问权限不会自动撤销')
    await expect(policyNotice).toContainText('含原创建者默认策略')

    await shot(adminPage, 'BL056-独立资产治理移交-亮色')
    await adminPage.evaluate(() => {
      document.documentElement.setAttribute('data-theme', 'brand-dark')
    })
    await shot(adminPage, 'BL056-独立资产治理移交-暗色')
    await adminPage.evaluate(() => {
      document.documentElement.setAttribute('data-theme', 'brand-light')
    })
    await adminPage.setViewportSize({ width: 390, height: 844 })
    await expect.poll(() => govModal.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await adminPage.setViewportSize({ width: 1440, height: 900 })

    // 选择新所有者「赵磊」、填写原因并确认移交
    await selectProOptionByText(adminPage, govModal.getByRole('button', { name: /新所有者（在职员工）/ }), /赵磊/)
    await govModal.getByTestId('governance-transfer-reason-input').fill('岗位调整交接独立文件集所有权')
    await govModal.getByTestId('governance-confirm-transfer-btn').click()

    await expect(govModal.getByTestId('governance-feedback-alert')).toContainText(fileDsName, { timeout: 15000 })
    await govModal.getByRole('button', { name: '关闭', exact: true }).click()
    await expect(govModal).toHaveCount(0)

    // 7. 移交后真实浏览器权限核验：
    //    (a) 新所有者赵磊立即获得「五级授权」与「删除」按钮，且点开五级授权可见原创建者李华策略仍完整保留；
    //    (b) 原所有者李华刷新后失去「五级授权」与「删除」按钮，但仍保留原有读权限。
    await clickSidebarMenuLink(zhaoPage, '租户工作区导航', '数据分析', '数据集')
    const zhaoDsRowAfter = zhaoPage.getByRole('row').filter({ hasText: fileDsName })
    await expect(zhaoDsRowAfter).toBeVisible({ timeout: 15000 })
    await expect(zhaoDsRowAfter.getByRole('button', { name: '五级授权' })).toBeVisible({ timeout: 15000 })
    await expect(zhaoDsRowAfter.getByRole('button', { name: '删除' })).toBeVisible()

    await zhaoDsRowAfter.getByRole('button', { name: '五级授权' }).click()
    const zhaoPolDialog = zhaoPage.getByRole('dialog')
    await expect(zhaoPolDialog).toContainText('五级数据授权策略', { timeout: 15000 })
    const zhaoPolList = zhaoPolDialog.getByRole('list', { name: '五级数据授权策略列表' })
    await expect(zhaoPolList.getByRole('listitem')).toHaveCount(2)
    // 原创建者策略完整保留（因赵磊未授员工名录读权，他人姓名按最小可见显示「不可见」，但保留的策略行与操作明晰可见且可由新所有者移除）
    await expect(zhaoPolList).toContainText('操作：查看、运行、编辑、组合、导出')
    await expect(zhaoPolList).toContainText('赵磊')
    await zhaoPolDialog.getByRole('button', { name: '取消', exact: true }).click()

    await clickSidebarMenuLink(liPage, '租户工作区导航', '数据分析', '数据集')
    const liDsRowAfter = liPage.getByRole('row').filter({ hasText: fileDsName })
    await expect(liDsRowAfter).toBeVisible({ timeout: 15000 })
    await expect(liDsRowAfter.getByRole('button', { name: '五级授权' })).toHaveCount(0)
    await expect(liDsRowAfter.getByRole('button', { name: '删除' })).toHaveCount(0)

    expect(errors).toEqual([])
  } finally {
    await adminCtx.close()
    await liCtx.close()
    await zhaoCtx.close()
    await env.stop()
  }
})
