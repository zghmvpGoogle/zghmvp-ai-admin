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

test('五级数据授权策略界面配置 → 受限分析师跨源组合分析与后端可复核导出', async ({ browser }, testInfo) => {
  test.setTimeout(360_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_policy', startWorker: true })
  const adminCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const analystCtx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const adminPage = await adminCtx.newPage()
  const analystPage = await analystCtx.newPage()
  adminPage.setDefaultTimeout(25_000)
  analystPage.setDefaultTimeout(25_000)
  const errors: string[] = []
  for (const p of [adminPage, analystPage]) {
    p.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`))
  }
  const watchConsoleErrors = (p: import('@playwright/test').Page) => {
    p.on('console', (m) => {
      if (m.type() === 'error') errors.push(`console.error: ${m.text()}`)
    })
  }

  const shot = async (page: import('@playwright/test').Page, name: string) => {
    await page.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true, animations: 'disabled' })
  }

  try {
    const id = randomBytes(3).toString('hex')
    const alphaCode = `e2e_p_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_p_b_${id}` })
    const adminPwd = `Test!Adm26#${id}`
    const analystPwd = `Test!Ana26#${id}`

    // 1. 管理员登录并进入 Alpha 租户（同步捕获本次真实租户访问令牌供初始化测试角色使用）
    let tenantToken = ''
    adminPage.on('response', async (resp) => {
      if (resp.url().endsWith('/api/v1/session/tenant') && resp.status() === 200) {
        try {
          const body = (await resp.json()) as { access_token?: string }
          if (body.access_token) tenantToken = body.access_token
        } catch {
          // ignore
        }
      }
    })
    await loginAndEnterAlpha(
      adminPage,
      seed.adminUsername,
      seed.initialPasswords[seed.adminUsername],
      adminPwd,
      alphaCode,
    )
    watchConsoleErrors(adminPage)
    expect(tenantToken).toBeTruthy()

    // 2. 通过管理员真实鉴权会话为受限分析师「赵磊」授予基础分析权限（无 analysis:dataset:manage）并建立协作项目
    const api = `${env.backendURL}/api/v1/tenant`
    const authHeaders = { Authorization: `Bearer ${tenantToken}` }

    const deptRes = await adminPage.request.get(`${api}/org/departments`, { headers: authHeaders })
    expect(deptRes.ok()).toBe(true)
    const deptTree = (await deptRes.json()) as {
      root: { department_id: string; name: string; children?: Array<{ department_id: string; name: string }> }
    }
    const sales2Dept =
      deptTree.root.children?.find((d) => d.name.includes('销售二部'))?.department_id ?? deptTree.root.department_id

    const empRes = await adminPage.request.get(`${api}/users/employees?keyword=SUBJ_ZL`, {
      headers: authHeaders,
    })
    expect(empRes.ok()).toBe(true)
    const empJson = (await empRes.json()) as { items: Array<{ employee_id: string; employee_no: string }> }
    const zhaoLeiId = empJson.items.find((e) => e.employee_no === 'SUBJ_ZL')?.employee_id
    expect(zhaoLeiId).toBeTruthy()

    const roleRes = await adminPage.request.post(`${api}/roles`, {
      headers: authHeaders,
      data: {
        code: `market_analyst_${id}`,
        name: '区域受限分析师',
        permission_codes: [
          'analysis:dataset:read',
          'analysis:canvas:read',
          'analysis:canvas:manage',
          'analysis:canvas:execute',
        ],
        data_scope: { type: 'department' },
        field_policies: [],
      },
    })
    expect(roleRes.status()).toBe(201)
    const roleId = ((await roleRes.json()) as { role_id: string }).role_id

    const assignRes = await adminPage.request.post(`${api}/roles/assignments`, {
      headers: authHeaders,
      data: {
        employee_id: zhaoLeiId,
        role_id: roleId,
        department_id: sales2Dept,
      },
    })
    expect(assignRes.status()).toBe(201)

    const projRes = await adminPage.request.post(`${api}/analysis/projects`, {
      headers: authHeaders,
      data: { name: '华东市场专项', description: '区域限行与可复核导出验收项目' },
    })
    expect(projRes.ok()).toBe(true)
    const projJson = (await projRes.json()) as { id: string; version: number }
    const projDetailRes = await adminPage.request.get(`${api}/analysis/projects/${projJson.id}`, {
      headers: authHeaders,
    })
    const projDetail = (await projDetailRes.json()) as {
      version: number
      members: Array<{ grantee_type: string; grantee_id: string; role: string; include_descendants: boolean }>
    }
    const membersRes = await adminPage.request.put(`${api}/analysis/projects/${projJson.id}/members`, {
      headers: authHeaders,
      data: {
        version: projDetail.version,
        members: [
          ...projDetail.members.map((m) => ({
            grantee_type: m.grantee_type,
            grantee_id: m.grantee_id,
            include_descendants: m.include_descendants,
            role: m.role,
          })),
          {
            grantee_type: 'employee',
            grantee_id: zhaoLeiId,
            include_descendants: false,
            role: 'analyst',
          },
        ],
      },
    })
    expect(membersRes.ok()).toBe(true)

    // 3. 管理员在浏览器界面显式保存两份持久文件数据集（归属「华东市场专项」）
    await clickSidebarMenuLink(adminPage, '租户工作区导航', '数据分析', '数据集')
    const adminDialog = adminPage.getByRole('dialog')

    const uploadFileDataset = async (datasetName: string, fileName: string, csvContent: string) => {
      await adminPage.getByRole('button', { name: '保存文件数据集', exact: true }).click()
      await expect(adminDialog).toBeVisible()
      const [chooser] = await Promise.all([
        adminPage.waitForEvent('filechooser'),
        adminDialog.getByRole('button', { name: /选择 \.xlsx/ }).click(),
      ])
      await chooser.setFiles({
        name: fileName,
        mimeType: 'text/csv',
        buffer: Buffer.from(csvContent, 'utf-8'),
      })
      await expect(adminDialog.getByText('字段结构与分析角色')).toBeVisible({ timeout: 15000 })
      const nameInput = adminDialog.getByLabel('数据集名称')
      await nameInput.fill(datasetName)
      await selectProOptionByText(adminPage, adminDialog.getByRole('button', { name: /所属项目/ }), '华东市场专项')
      await adminDialog.getByRole('button', { name: '保存到持久文件数据集', exact: true }).click()
      await expect(adminDialog).toHaveCount(0, { timeout: 15000 })
      const row = adminPage.getByRole('row').filter({ hasText: datasetName })
      await expect(row).toBeVisible({ timeout: 15000 })
      await expect(row).toContainText('项目：华东市场专项')
    }

    await uploadFileDataset(
      '区域价格表',
      'region_prices.csv',
      'city,sku,price\n华东一城,SKU-A,120\n华东一城,SKU-B,180\n华北二城,SKU-C,999\n',
    )
    await uploadFileDataset('商品折扣表', 'sku_discounts.csv', 'sku,discount\nSKU-A,10\nSKU-B,20\nSKU-C,30\n')

    // 4. 管理员通过「五级授权」界面为赵磊配置区域业务键限行（city = 华东一城）+ 组合/导出许可 + summary 模型档位
    const priceRow = adminPage.getByRole('row').filter({ hasText: '区域价格表' })
    await priceRow.getByRole('button', { name: '五级授权' }).click()
    await expect(adminDialog).toContainText('区域价格表 · 五级数据授权策略')

    // 亮暗双模式与窄屏溢出检查
    await shot(adminPage, '五级授权弹窗-亮色')
    await adminPage.evaluate(() => {
      document.documentElement.setAttribute('data-theme', 'brand-dark')
    })
    await shot(adminPage, '五级授权弹窗-暗色')
    await adminPage.evaluate(() => {
      document.documentElement.setAttribute('data-theme', 'brand-light')
    })
    await adminPage.setViewportSize({ width: 390, height: 844 })
    await expect.poll(() => adminDialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await adminPage.setViewportSize({ width: 1440, height: 900 })

    await selectProOptionByText(adminPage, adminDialog.getByRole('button', { name: /选择员工/ }), /赵磊/)
    await selectProOptionByText(adminPage, adminDialog.getByRole('button', { name: /业务键列名 1/ }), 'city')
    await adminDialog.getByLabel('业务键取值 1').fill('华东一城')
    await selectProOptionByText(adminPage, adminDialog.getByRole('button', { name: /模型访问档位/ }), /仅汇总结果/)
    await adminDialog.getByText('组合', { exact: true }).click()
    await adminDialog.getByText('导出', { exact: true }).click()
    await adminDialog.getByRole('button', { name: '加入策略列表' }).click()
    await expect(adminDialog.getByRole('list', { name: '五级数据授权策略列表' })).toContainText(
      '业务键：city ∈ [华东一城]',
    )
    await adminDialog.getByRole('button', { name: '保存授权策略', exact: true }).click()
    await expect(adminDialog).toHaveCount(0, { timeout: 15000 })

    // 5. 管理员为「商品折扣表」授予赵磊整表行范围 + 组合/导出许可
    const discountRow = adminPage.getByRole('row').filter({ hasText: '商品折扣表' })
    await discountRow.getByRole('button', { name: '五级授权' }).click()
    await expect(adminDialog).toContainText('商品折扣表 · 五级数据授权策略')
    await selectProOptionByText(adminPage, adminDialog.getByRole('button', { name: /选择员工/ }), /赵磊/)
    await selectProOptionByText(adminPage, adminDialog.getByRole('button', { name: /行级范围模式/ }), /整表行范围/)
    await adminDialog.getByText('组合', { exact: true }).click()
    await adminDialog.getByText('导出', { exact: true }).click()
    await adminDialog.getByRole('button', { name: '加入策略列表' }).click()
    await adminDialog.getByRole('button', { name: '保存授权策略', exact: true }).click()
    await expect(adminDialog).toHaveCount(0, { timeout: 15000 })

    // 6. 受限分析师「赵磊」登录新会话：独立分析下不泄露仅限项目内授权的数据集，切换至「项目：华东市场专项」可见且无管理按钮
    await loginAndEnterAlpha(analystPage, 'zhao_lei', seed.initialPasswords.zhao_lei, analystPwd, alphaCode)
    watchConsoleErrors(analystPage)
    await clickSidebarMenuLink(analystPage, '租户工作区导航', '数据分析', '数据集')
    await expect(analystPage.getByRole('button', { name: /按分析项目查看授权数据集/ })).toBeVisible({ timeout: 15000 })
    await expect(analystPage.getByRole('row').filter({ hasText: '区域价格表' })).toHaveCount(0)
    await selectProOptionByText(
      analystPage,
      analystPage.getByRole('button', { name: /按分析项目查看授权数据集/ }),
      '项目：华东市场专项',
    )
    await expect(analystPage.getByRole('row').filter({ hasText: '区域价格表' })).toBeVisible({ timeout: 15000 })
    await expect(analystPage.getByRole('row').filter({ hasText: '商品折扣表' })).toBeVisible({ timeout: 15000 })
    await expect(analystPage.getByRole('button', { name: '五级授权' })).toHaveCount(0)
    await expect(analystPage.getByRole('button', { name: '新建数据集' })).toHaveCount(0)

    // 7. 赵磊进入「华东市场专项」新建画布，组合「区域价格表」与「商品折扣表」并正式保存运行
    await clickSidebarMenuLink(analystPage, '租户工作区导航', '数据分析', '分析画布')
    await expect(analystPage).toHaveURL(/\/analysis\/canvas$/, { timeout: 15000 })
    await expect(analystPage.getByRole('group', { name: '工作区入口' })).toBeVisible({ timeout: 15000 })
    await analystPage.getByRole('button', { name: '华东市场专项', exact: true }).click()
    await analystPage.getByRole('button', { name: '在项目中新建画布' }).click()
    await expect(analystPage).toHaveURL(/\/analysis\/canvas\/new/, { timeout: 15000 })

    const library = analystPage.getByRole('complementary', { name: '节点库' })
    const graph = analystPage.getByRole('region', { name: '分析计划' })
    const analystDialog = analystPage.getByRole('dialog')
    const card = (name: string) =>
      graph
        .locator('.react-flow__node')
        .filter({ has: analystPage.getByRole('button', { name: new RegExp(`^${name}(?: \\d+)?$`) }) })

    await selectProOptionByText(analystPage, library.getByRole('button', { name: /读取数据集/ }), '区域价格表')
    await expect(library.getByRole('button', { name: '区域价格表', exact: true })).toBeVisible({ timeout: 15000 })
    await selectProOptionByText(analystPage, library.getByRole('button', { name: /读取数据集/ }), '商品折扣表')
    await expect(library.getByRole('button', { name: '商品折扣表', exact: true })).toBeVisible({ timeout: 15000 })

    // 添加「关联」节点并在配置弹窗内绑定左右表与匹配列 sku
    await library.getByRole('button', { name: '关联', exact: true }).click()
    await expect(card('关联')).toBeVisible()
    await card('关联').dblclick()
    await expect(analystDialog).toBeVisible()
    await selectProOptionByText(analystPage, analystDialog.getByRole('button', { name: /左表( |$)/ }), '区域价格表')
    await selectProOptionByText(analystPage, analystDialog.getByRole('button', { name: /右表( |$)/ }), '商品折扣表')
    await selectProOptionByText(analystPage, analystDialog.getByRole('button', { name: /左表匹配列/ }), 'sku')
    await selectProOptionByText(analystPage, analystDialog.getByRole('button', { name: /右表唯一键/ }), 'sku')
    await analystDialog.getByRole('button', { name: '应用', exact: true }).click()
    await expect(analystDialog).toHaveCount(0)

    // 正式保存画布并运行
    await analystPage.getByRole('button', { name: '保存画布', exact: true }).click()
    await analystDialog.getByLabel('画布名称').fill('华东价格联合分析')
    await analystDialog.getByRole('button', { name: '保存', exact: true }).click()
    await expect(analystPage.getByText('版本 1', { exact: true })).toBeVisible({ timeout: 15000 })

    await analystPage.getByRole('button', { name: '运行画布', exact: true }).click()
    const resultRegion = analystPage.getByRole('region', { name: '节点结果' })
    await expect(resultRegion).toContainText('SKU-A', { timeout: 20000 })
    await expect(resultRegion).toContainText('SKU-B')
    await expect(resultRegion).toContainText('华东一城')
    await expect(resultRegion).not.toContainText('华北二城')
    await expect(resultRegion).not.toContainText('SKU-C')
    await expect(resultRegion).not.toContainText('999')

    // 8. 触发后端可复核 CSV 导出并执行源数据重算复核
    await analystPage.getByRole('button', { name: /导出节点.*结果表格/ }).click()
    await expect(analystDialog).toContainText('可复核表格导出')
    await selectProOptionByText(analystPage, analystPage.getByTestId('export-format-select'), /CSV 表格/)
    await analystPage.getByTestId('create-analysis-export-btn').click()

    const evidencePanel = analystPage.getByTestId('export-evidence-panel')
    await expect(evidencePanel).toBeVisible({ timeout: 20000 })
    await expect(evidencePanel).toContainText('CSV (.csv)')
    await expect(evidencePanel).toContainText('2 行')
    await shot(analystPage, '受限分析师可复核导出成功')

    await analystPage.getByTestId('verify-analysis-export-btn').click()
    await expect(analystPage.getByTestId('verify-status-chip')).toContainText('复核一致', { timeout: 20000 })

    expect(errors).toEqual([])
  } finally {
    await adminCtx.close()
    await analystCtx.close()
    await env.stop()
  }
})
