import { randomBytes } from 'node:crypto'
import { mkdirSync, readFileSync } from 'node:fs'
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

test('BL-030 正式静态图（SVG/PNG）与可编辑办公文档（PDF/Word/PPT）全链路导出与复核', async ({ browser }, testInfo) => {
  test.setTimeout(360_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_bl030', startWorker: true })
  const ctx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
    acceptDownloads: true,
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

  const externalShotDir = process.env.BL030_SHOT_DIR?.trim()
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
    const alphaCode = `e2e_bl030_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_bl030_b_${id}` })
    const adminPwd = `Test!Bl30#${id}`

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

    // 1. 准备真实业务数据：11 个区域持久文件数据集 + 含饼图节点画布 + 静态封版报告 v1
    const csvLines = [
      'region,sales',
      ...Array.from({ length: 11 }, (_, i) => `区域${String(i + 1).padStart(2, '0')},100`),
    ]
    const csvB64 = Buffer.from(`${csvLines.join('\n')}\n`, 'utf-8').toString('base64')
    const dsRes = await page.request.post(`${api}/analysis/datasets/file`, {
      headers,
      data: {
        name: '全国十一区域销售',
        original_filename: 'regions_11.csv',
        batch_label: '正式批次',
        xlsx: csvB64,
        sheet: 'CSV',
        file_format: 'csv',
        selected_columns: [
          { index: 1, name: 'region', kind: 'dimension' },
          { index: 2, name: 'sales', kind: 'measure' },
        ],
      },
    })
    expect(dsRes.ok()).toBe(true)
    const datasetId = ((await dsRes.json()) as { id: string }).id

    const canvasRes = await page.request.post(`${api}/analysis/canvases`, {
      headers,
      data: {
        name: '正式图文办公导出画布',
        definition: {
          schema_version: 2,
          nodes: [
            { id: 'src', type: 'dataset', config_version: 1, config: { dataset_id: datasetId } },
            {
              id: 'agg',
              type: 'aggregate',
              config_version: 1,
              config: {
                groups: ['region'],
                measures: [{ op: 'sum', column: 'sales', alias: 'sales_sum' }],
              },
            },
            {
              id: 'pie_chart',
              type: 'chart',
              config_version: 1,
              config: {
                chart_type: 'pie',
                axis: 'region',
                measures: ['sales_sum'],
                title: '十一区域销售占比',
              },
            },
          ],
          edges: [
            { id: 'e1', source: 'src', source_port: 'output', target: 'agg', target_port: 'main', ordinal: 0 },
            { id: 'e2', source: 'agg', source_port: 'output', target: 'pie_chart', target_port: 'main', ordinal: 0 },
          ],
        },
      },
    })
    expect(canvasRes.ok()).toBe(true)
    const canvasId = ((await canvasRes.json()) as { id: string }).id

    const reportRes = await page.request.post(`${api}/analysis/reports`, {
      headers,
      data: {
        title: '季度区域正式交付报告',
        mode: 'static',
        blocks: [
          {
            block_id: 'b_chart',
            block_type: 'canvas_chart',
            title: '十一区域销售分布',
            canvas_id: canvasId,
            node_id: 'pie_chart',
            port: 'output',
            chart_config: { chart_type: 'pie', axis: 'region', measures: ['sales_sum'] },
          },
          {
            block_id: 'b_note',
            block_type: 'ai_conclusion',
            title: '业务观察备注',
            conclusion_category: 'hypothesis',
            content: '各区域均分表现稳定，后续可结合渠道明细进一步分析。',
          },
        ],
      },
    })
    expect(reportRes.ok()).toBe(true)
    const reportId = ((await reportRes.json()) as { id: string }).id

    const pubRes = await page.request.post(`${api}/analysis/reports/${reportId}/publish`, {
      headers,
      data: { version: 1, publish_note: 'BL-030 正式签发' },
    })
    expect(pubRes.ok()).toBe(true)

    // 2. 进入分析画布，运行画布并选中图表节点，打开后端可复核分析结果导出弹窗
    await page.goto(`/analysis/canvas/${canvasId}`)
    const graph = page.getByRole('region', { name: '分析计划' })
    await expect(graph).toBeVisible({ timeout: 20000 })
    const chartNode = graph.locator('.react-flow__node').filter({ hasText: '图表展示 1' }).first()
    await expect(chartNode).toBeVisible({ timeout: 15000 })
    await chartNode.click()

    await page.getByRole('button', { name: '运行画布', exact: true }).click()
    await expect(page.getByRole('button', { name: /导出节点.*分析结果/ })).toBeEnabled({ timeout: 20000 })
    await page.getByRole('button', { name: /导出节点.*分析结果/ }).click()
    const dialog = page.getByRole('dialog')
    await expect(dialog).toBeVisible({ timeout: 15000 })
    await expect(dialog).toContainText('导出分析结果')

    // 生成 PNG 高清静态图并核验下载字节魔数 + 二次复核一致
    await selectProOptionByText(page, page.getByTestId('export-format-select'), /PNG 高清图/)
    await page.getByTestId('create-analysis-export-btn').click()

    const evidencePanel = page.getByTestId('export-evidence-panel')
    await expect(evidencePanel).toBeVisible({ timeout: 30000 })
    await expect(evidencePanel).toContainText('PNG 高清图 (.png)')
    await expect(evidencePanel).toContainText('11 行')

    const [pngDownload] = await Promise.all([
      page.waitForEvent('download'),
      page.getByTestId('download-analysis-export-btn').click(),
    ])
    expect(pngDownload.suggestedFilename()).toMatch(/\.png$/i)
    const pngPath = await pngDownload.path()
    expect(pngPath).toBeTruthy()
    const pngBytes = readFileSync(pngPath)
    expect(pngBytes.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))).toBe(true)

    await page.getByTestId('verify-analysis-export-btn').click()
    await expect(page.getByTestId('verify-status-chip')).toContainText('复核一致', { timeout: 20000 })

    // 再生成 Word (.docx) 正式文档并核验 ZIP 魔数
    await selectProOptionByText(page, page.getByTestId('export-format-select'), /Word 可编辑文档/)
    await page.getByTestId('create-analysis-export-btn').click()
    await expect(evidencePanel).toContainText('Word 文档 (.docx)', { timeout: 30000 })

    const [docxDownload] = await Promise.all([
      page.waitForEvent('download'),
      page.getByTestId('download-analysis-export-btn').click(),
    ])
    expect(docxDownload.suggestedFilename()).toMatch(/\.docx$/i)
    const docxPath = await docxDownload.path()
    expect(docxPath).toBeTruthy()
    const docxBytes = readFileSync(docxPath)
    expect(docxBytes.subarray(0, 4).equals(Buffer.from([0x50, 0x4b, 0x03, 0x04]))).toBe(true)

    await shot('bl030-export-modal-1440-light')
    await dialog.getByRole('button', { name: '关闭', exact: true }).click()
    await expect(dialog).toHaveCount(0, { timeout: 10000 })

    // 3. 进入分析报告页 → 静态快照与导出，核验 6 种正式格式按钮并真实下载 PDF / Word / PPT
    await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', '分析报告')
    await expect(page.getByRole('option', { name: /季度区域正式交付报告/ })).toBeVisible({ timeout: 20000 })
    await page.getByRole('option', { name: /季度区域正式交付报告/ }).click()
    await page.getByRole('tab', { name: /静态快照与导出/ }).click()
    await expect(page.getByTestId('snapshot-verification-card')).toBeVisible({ timeout: 20000 })

    for (const label of ['导出 PDF', '导出 Word', '导出 PPT', '导出 HTML', '导出 Markdown', '导出 JSON']) {
      await expect(page.getByRole('button', { name: label })).toBeVisible()
    }

    const [repPdf] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: '导出 PDF' }).click(),
    ])
    expect(repPdf.suggestedFilename()).toMatch(/\.pdf$/i)
    const repPdfPath = await repPdf.path()
    expect(readFileSync(repPdfPath).subarray(0, 5).toString('ascii')).toBe('%PDF-')

    const [repDocx] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: '导出 Word' }).click(),
    ])
    expect(repDocx.suggestedFilename()).toMatch(/\.docx$/i)
    const repDocxPath = await repDocx.path()
    expect(
      readFileSync(repDocxPath)
        .subarray(0, 4)
        .equals(Buffer.from([0x50, 0x4b, 0x03, 0x04])),
    ).toBe(true)

    const [repPptx] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: '导出 PPT' }).click(),
    ])
    expect(repPptx.suggestedFilename()).toMatch(/\.pptx$/i)
    const repPptxPath = await repPptx.path()
    expect(
      readFileSync(repPptxPath)
        .subarray(0, 4)
        .equals(Buffer.from([0x50, 0x4b, 0x03, 0x04])),
    ).toBe(true)

    await shot('bl030-reports-export-1440-light')

    // 4. 切换暗色主题 + 1024px 视口截屏与横向溢出核查（/interface-review）
    await page.getByRole('button', { name: /切换至暗色模式/ }).click()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'brand-dark')
    await shot('bl030-reports-export-1440-dark')

    await page.setViewportSize({ width: 1024, height: 768 })
    await expect
      .poll(
        async () => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
        { timeout: 5000 },
      )
      .toBeLessThanOrEqual(2)
    await shot('bl030-reports-export-1024-dark')

    expect(errors).toEqual([])
  } finally {
    await ctx.close()
    await env.stop()
  }
})
