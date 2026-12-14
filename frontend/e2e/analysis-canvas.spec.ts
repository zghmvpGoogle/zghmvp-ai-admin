import { randomBytes, randomUUID } from 'node:crypto'
import { test, expect, type APIResponse } from '@playwright/test'
import { startFullstackEnv } from './support/fullstack-harness'
import { clickSidebarMenuLink, selectProOptionByText } from './support/ui-helpers'

test('分析画布 · 分支、节点预览、配方、协作与双栏亮暗布局', async ({ browser }, testInfo) => {
  // 包含临时租户开通、刷新恢复草稿、单源和多源候选预览与亮暗多视口验收。
  test.setTimeout(420_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_canvas', startWorker: true })
  const ctx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const page = await ctx.newPage()
  const errors: string[] = []
  const staleId = randomUUID()
  const stalePath = `/analysis/canvases/${staleId}`
  let cancelling = false
  page.on('pageerror', (e) => errors.push(e.message))
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  const dialog = page.getByRole('dialog')
  const library = page.getByRole('complementary', { name: '节点库' })
  const graph = page.getByRole('region', { name: '分析计划' })
  const card = (name: string) => graph.locator('.react-flow__node').filter({ has: button(name) })
  const add = async (name: string) => {
    await library.getByRole('button', { name, exact: true }).click()
    await expect(dialog).toHaveCount(0)
    await card(name).dblclick()
    await expect(dialog).toBeVisible()
  }
  const drop = async (name: string) => {
    const target = name === '添加空白数据源' ? graph : graph.locator('.react-flow')
    // 首张卡片会自动居中。拖到右侧空白处，避免后一张卡片遮住前一张的输出端口。
    const width = await target.evaluate((element) => element.clientWidth)
    const x = Math.round(width * (name === '添加空白数据源' ? 0.5 : 0.8))
    await library.getByRole('button', { name, exact: true }).dragTo(target, { targetPosition: { x, y: 125 } })
    await expect(card(name === '添加空白数据源' ? '读取数据集' : name)).toBeVisible()
    await expect(dialog).toHaveCount(0)
  }
  const placeWithoutAttachment = async (name: string) => {
    const edges = graph.locator('.react-flow__edge')
    const count = await edges.count()
    await library.getByRole('button', { name, exact: true }).click()
    await expect(card(name)).toContainText('待连线')
    await expect(edges).toHaveCount(count)
    await button('撤销').click()
    await expect(card(name)).toHaveCount(0)
  }
  const shot = async (name: string) => {
    await page.screenshot({ path: testInfo.outputPath(name + '.png'), fullPage: true, animations: 'disabled' })
  }
  try {
    const id = randomBytes(3).toString('hex'),
      alphaCode = `e2e_c_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_c_b_${id}` })
    const password = `Test!Canvas26#${id}`
    await page.goto('/login')
    await page.getByPlaceholder('请输入用户名或邮箱').fill(seed.adminUsername)
    const current = seed.initialPasswords[seed.adminUsername]
    await page.getByPlaceholder('请输入密码').fill(current)
    await button('登录').click()
    await expect(page).toHaveURL(/\/change-password$/, { timeout: 15000 })
    await page.getByPlaceholder('请输入当前密码').fill(current)
    await page.getByPlaceholder('请输入新密码').fill(password)
    await page.getByPlaceholder('请再次输入新密码').fill(password)
    await button('确认修改密码').click()
    await page.getByRole('button', { name: new RegExp(alphaCode) }).click()
    await expect(page.getByTestId('tenant-header-name')).toBeVisible({ timeout: 15000 })
    page.on('console', (m) => {
      if (m.type() === 'error') {
        if (cancelling && m.location().url.endsWith('/execute') && m.text().includes('409')) return
        if (m.location().url.endsWith(stalePath) && m.text().includes('404')) return
        errors.push(m.text())
      }
    })
    const go = async (name: string) => {
      await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', name)
    }
    await go('数据集')
    await button('新建数据集').click()
    await dialog.getByLabel('数据集名称').fill('部门概况')
    await selectProOptionByText(page, dialog.getByRole('button', { name: /来源/ }), '部门')
    await button('保存').click()
    await expect(page.locator('tbody')).toContainText('部门概况')
    await button('新建数据集').click()
    await dialog.getByLabel('数据集名称').fill('部门对照')
    await selectProOptionByText(page, dialog.getByRole('button', { name: /来源/ }), '部门')
    await button('保存').click()
    await expect(page.locator('tbody')).toContainText('部门对照')
    await button('新建数据集').click()
    await dialog.getByLabel('数据集名称').fill('员工分布')
    await selectProOptionByText(page, dialog.getByRole('button', { name: /来源/ }), '员工')
    await button('保存').click()
    await expect(page.locator('tbody')).toContainText('员工分布')
    await button('新建数据集').click()
    await dialog.getByLabel('数据集名称').fill('临时部门')
    await selectProOptionByText(page, dialog.getByRole('button', { name: /来源/ }), '部门')
    await button('保存').click()
    const temporary = page.getByRole('row').filter({ hasText: '临时部门' })
    await expect(temporary).toBeVisible()
    // 只提供历史记录，不发模型请求。复现选中标记压住分钟末位的场景。
    const item = {
      conversation_id: randomUUID(),
      title: '解读本次汇总结果',
      created_at: '2026-12-13T07:09:00Z',
      has_pending_confirmation: false,
    }
    const conversations = '**/api/v1/tenant/ai/analysis/conversations'
    await page.route(`${conversations}?*`, (route) =>
      route.fulfill({ json: { items: [item], total: 1, page: 1, page_size: 100 } }),
    )
    await page.route(`${conversations}/${item.conversation_id}`, (route) =>
      route.fulfill({ json: { ...item, messages: [], pending_confirmations: [] } }),
    )
    await go('分析画布')
    await expect(graph).toContainText('从一个数据集开始分析', { timeout: 15000 })
    const history = page.getByRole('button', { name: /分析会话历史/ })
    await history.click()
    const option = page.getByRole('option', { name: /解读本次汇总结果/ })
    await option.click()
    await expect(history).toContainText(/\d{2}:09/)
    // 关闭后立即重开，覆盖上一次退出动画尚未结束时的键盘操作。
    for (let count = 0; count < 2; count++) {
      await history.click()
      await page.keyboard.press('Escape')
      await expect(history).toHaveAttribute('aria-expanded', 'false')
    }
    await expect(option).toBeHidden()
    await expect(history).toBeFocused()
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 })
      await history.click()
      await expect(option).toHaveAttribute('aria-selected', 'true')
      const time = await option.getByText(/\d{2}:09/).boundingBox()
      const check = await option.locator('.list-box-item__indicator').boundingBox()
      if (!time || !check) throw new Error('会话时间或选中标记不可见')
      expect(time.x + time.width).toBeLessThanOrEqual(check.x)
      await shot(`会话历史-${String(width)}`)
      await page.keyboard.press('Escape')
      await expect(option).toBeHidden()
    }
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.unroute(`${conversations}?*`)
    await page.unroute(`${conversations}/${item.conversation_id}`)
    const stale = page.waitForResponse((response) => response.url().endsWith(stalePath))
    await page.goto(`/analysis/canvas?canvas_id=${staleId}`)
    expect((await stale).status()).toBe(404)
    await expect(page).toHaveURL(/\/analysis\/canvas$/, { timeout: 15000 })
    await expect(graph).toContainText('选择数据集或拖入空白数据源')
    await drop('添加空白数据源')
    await expect(card('读取数据集')).toContainText('待配置')
    await expect(page.getByText('个人草稿已保存')).toBeVisible()
    await card('读取数据集').dblclick()
    await selectProOptionByText(page, dialog.getByRole('button', { name: /数据集/ }), '临时部门')
    await button('应用').click()
    await expect(card('读取数据集')).toContainText('临时部门')
    await drop('筛选')
    await expect(card('筛选')).toContainText('待连线')
    await expect(graph.locator('.react-flow__edge')).toHaveCount(0)
    await expect(page.getByText('个人草稿已保存')).toBeVisible()
    await page.reload()
    await expect(card('筛选')).toContainText('待连线')
    await card('筛选').click()
    await expect(dialog).toHaveCount(0)
    await card('筛选').dblclick()
    await expect(dialog).toContainText('请先连接「输入」端口')
    await expect(button('应用')).toBeDisabled()
    await shot('待连线筛选')
    await page.setViewportSize({ width: 320, height: 800 })
    await expect.poll(() => dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await shot('窄屏待连线筛选')
    await page.setViewportSize({ width: 1440, height: 900 })
    await dialog.getByText('取消', { exact: true }).click()
    const sourceOutput = card('读取数据集').locator('[data-handleid="output"]')
    const filterInput = card('筛选').locator('[data-handleid="main"]')
    await expect
      .poll(async () => {
        const out = await sourceOutput.boundingBox()
        const input = await filterInput.boundingBox()
        return Boolean(out && input && out.x + out.width < input.x)
      })
      .toBe(true)
    await sourceOutput.dragTo(filterInput)
    await expect(card('筛选')).toContainText('待配置')
    await expect(button('预览节点')).toBeDisabled()
    await expect(button('运行画布')).toBeDisabled()
    await button('保存画布').click()
    await dialog.getByLabel('画布名称').fill('待配置验证')
    await button('保存').click()
    await expect(dialog).toContainText('筛选（step_2）请双击节点完成配置')
    await dialog.getByText('取消', { exact: true }).click()
    await card('筛选').dblclick()
    await expect(dialog.getByRole('button', { name: /上游节点/ })).toContainText('临时部门')
    await expect(dialog.getByRole('button', { name: /筛选列/ })).toContainText('name')
    await button('应用').click()
    await expect(page.getByText('个人草稿已保存')).toBeVisible()
    await go('数据集')
    await temporary.getByRole('button', { name: '删除' }).click()
    await button('确认删除').click()
    await expect(temporary).toHaveCount(0)
    await go('分析画布')
    await expect(page.getByText(/丢弃草稿后可重新创建画布/)).toBeVisible()
    await shot('个人草稿不可用')
    await button('丢弃草稿并重新开始').click()
    await button('丢弃草稿').click()
    await expect(library.getByRole('button', { name: /读取数据集/ })).toBeEnabled()
    await expect(page.getByText('从一个数据集开始分析')).toBeVisible()
    const search = library.getByRole('textbox', { name: '搜索节点' })
    await search.fill('求平均')
    await expect(library.getByRole('button', { name: '分组汇总' })).toBeVisible()
    await expect(library.getByRole('button', { name: '排序' })).toHaveCount(0)
    await search.clear()
    await shot('空白画布')
    await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), '部门概况')
    await expect(dialog).toHaveCount(0)
    await expect(page.locator('.react-flow__node')).toHaveCount(1, { timeout: 15000 })
    const chat = page.getByRole('complementary', { name: '分析对话' })
    await expect(chat.getByRole('textbox')).toBeVisible()
    await chat.getByRole('button', { name: '支持哪些节点类型' }).click()
    await expect(chat.getByRole('textbox')).toHaveValue('支持哪些节点类型')
    await add('输出')
    await expect(dialog.getByText(/请先添加分组汇总/)).toBeVisible()
    await dialog.getByRole('button', { name: /默认展示/ }).click()
    await expect(page.getByRole('option', { name: '透视表' })).toHaveAttribute('aria-disabled', 'true')
    await page.keyboard.press('Escape')
    await dialog.getByText('取消', { exact: true }).click()
    await button('撤销').click()
    await add('条件分流')
    await button('应用').click()
    const split = page.locator('.react-flow__node').filter({ hasText: '条件分流' })
    await expect(split.locator('[data-handleid="matched"]')).toHaveCount(1)
    await expect(split.locator('[data-handleid="unmatched"]')).toHaveCount(1)
    await expect(split.getByText('name · String', { exact: true })).toHaveCount(2)
    await expect(page.getByText('个人草稿已保存')).toBeVisible()
    await page.reload()
    await expect(split).toBeVisible({ timeout: 15000 })
    await split.getByRole('button', { name: '预览条件分流的未匹配端口' }).click()
    await dialog.getByRole('textbox').fill('测试部门')
    await button('运行').click()
    await expect(page.getByText('候选预览 · 尚未正式保存')).toBeVisible()
    await expect(page.getByRole('region', { name: '节点结果' }).locator('tbody td').first()).toBeVisible()
    await expect(page.locator('.react-flow__node').getByText('已完成')).toHaveCount(2)
    await expect(page.locator('.react-flow__node').getByText('待运行')).toHaveCount(0)
    await shot('个人草稿端口预览')
    await button('未匹配').click()
    await add('输出')
    await button('应用').click()
    await expect(page.locator('.react-flow__edge')).toHaveCount(2)
    await expect(page.getByText('候选预览 · 尚未正式保存')).toHaveCount(0)
    await button('配置节点').click()
    await expect(dialog.getByRole('button', { name: /上游节点/ })).toContainText('未匹配')
    await selectProOptionByText(page, dialog.getByRole('button', { name: /上游节点/ }), '断开连线')
    await button('应用').click()
    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    await expect(page.getByText('待连线 · 请连接输入端口', { exact: true })).toBeVisible()
    await button('适应画布').click()
    const input = page
      .locator('.react-flow__node')
      .filter({ has: page.getByRole('button', { name: '输出', exact: true }) })
      .locator('[data-handleid="main"]')
    await split.locator('[data-handleid="matched"]').dragTo(input)
    await expect(page.locator('.react-flow__edge')).toHaveCount(2)
    await expect(page.locator('.react-flow__node').filter({ has: button('输出') })).toContainText('name · String')
    await expect(page.getByText('个人草稿已保存')).toBeVisible()
    await page
      .getByTestId('rf__edge-edge_2')
      .locator('.react-flow__edgeupdater-source')
      .dragTo(split.locator('[data-handleid="unmatched"]'))
    await button('配置节点').click()
    await expect(dialog.getByRole('button', { name: /上游节点/ })).toContainText('未匹配')
    await dialog.getByText('取消', { exact: true }).click()
    await button('撤销').click()
    await expect(page.locator('.react-flow__edge')).toHaveCount(2)
    await button('撤销').click()
    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    await button('撤销').click()
    await expect(page.locator('.react-flow__edge')).toHaveCount(2)
    await button('撤销').click()
    await button('撤销').click()
    await button('匹配').click()
    await add('分组汇总')
    await page.setViewportSize({ width: 320, height: 800 })
    await expect
      .poll(() =>
        dialog.evaluate((el) => {
          const r = el.getBoundingClientRect()
          return (
            Math.abs(r.left + r.width / 2 - window.innerWidth / 2) +
            Math.abs(r.top + r.height / 2 - window.innerHeight / 2)
          )
        }),
      )
      .toBeLessThan(3)
    await expect.poll(() => dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await shot('窄屏分组汇总')
    await page.setViewportSize({ width: 1440, height: 900 })
    await dialog.getByText('name', { exact: true }).click()
    await button('应用').click()
    await button('撤销').click()
    await expect(card('分组汇总')).toContainText('待配置')
    await button('撤销').click()
    await expect(page.locator('.react-flow__node')).toHaveCount(2)
    await button('重做').click()
    await expect(card('分组汇总')).toContainText('待配置')
    await button('重做').click()
    await expect(page.locator('.react-flow__node')).toHaveCount(3)
    await add('图表展示')
    await selectProOptionByText(page, dialog.getByRole('button', { name: /图表类型/ }), '折线图')
    await expect(dialog.getByRole('button', { name: /横轴或分类维度/ })).toContainText('name')
    await button('应用').click()
    await library.getByRole('button', { name: '部门概况', exact: true }).click()
    await add('SQL')
    await expect(dialog.locator('.monaco-editor').first()).toBeVisible({ timeout: 20000 })
    await expect
      .poll(() =>
        dialog.evaluate((el) => {
          const r = el.getBoundingClientRect()
          return (
            Math.abs(r.left + r.width / 2 - window.innerWidth / 2) +
            Math.abs(r.top + r.height / 2 - window.innerHeight / 2)
          )
        }),
      )
      .toBeLessThan(3)
    await shot('代码配置')
    await button('应用').click()
    const nodes = page.locator('.react-flow__node')
    await expect(nodes).toHaveCount(5)
    const positions = () => nodes.evaluateAll((items) => items.map((item) => getComputedStyle(item).transform))
    const viewport = page.locator('.react-flow__viewport')
    const transform = () => viewport.evaluate((el) => getComputedStyle(el).transform)
    const scale = () => viewport.evaluate((el) => new DOMMatrixReadOnly(getComputedStyle(el).transform).a)
    const beforeLayout = await positions()
    const beforeFit = await transform()
    await button('自动布局').click()
    // 初始五个节点也可能全部可见。要等异步布局落位和下一帧适配视口分别完成。
    await expect.poll(positions).not.toEqual(beforeLayout)
    await expect.poll(transform).not.toBe(beforeFit)
    await expect(button('配置节点')).toBeEnabled()
    await expect
      .poll(() =>
        page.locator('.react-flow').evaluate((graph) => {
          const bounds = graph.getBoundingClientRect()
          return [...graph.querySelectorAll('.react-flow__node')].filter((node) => {
            const rect = node.getBoundingClientRect()
            return (
              rect.left >= bounds.left &&
              rect.right <= bounds.right &&
              rect.top >= bounds.top &&
              rect.bottom <= bounds.bottom
            )
          }).length
        }),
      )
      .toBe(5)
    const fitted = await transform()
    const fittedScale = await scale()
    await button('放大').click()
    await expect.poll(transform).not.toBe(fitted)
    await expect.poll(scale).toBeGreaterThan(fittedScale)
    const zoomed = await transform()
    await button('配置节点').click()
    await button('应用').click()
    await expect(dialog).toHaveCount(0)
    await page.evaluate(
      () => new Promise<number>((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
    )
    await expect(viewport).toHaveCSS('transform', zoomed)
    await button('适应画布').click()
    await button('保存画布').click()
    await dialog.getByLabel('画布名称').fill('部门统计配方')
    await button('保存').click()
    await expect(page.getByText('版本 1', { exact: true })).toBeVisible({ timeout: 15000 })
    await expect(page).toHaveURL(/\/analysis\/canvas\?canvas_id=[a-f0-9-]{36}$/)
    const recipeUrl = page.url()
    await button('运行画布').click()
    await dialog.getByRole('textbox').fill('测试部门')
    // 浏览器在取消送达后会中止原 fetch。转发这次真实执行并保留上游响应，
    // 即使浏览器不再触发 response 事件，仍核对服务端取消状态与错误码。
    let execution: Promise<APIResponse> | undefined
    let runPath: string | undefined
    await page.route(
      '**/execute',
      async (route) => {
        const body = route.request().postDataJSON() as { run_id: string }
        runPath = `/api/v1/tenant/analysis/runs/${body.run_id}`
        execution = route.fetch()
        await route.fulfill({ response: await execution })
      },
      { times: 1 },
    )
    // 本地“等待中”早于服务端登记。等首个同编号的进度响应，再验证真实运行的取消。
    const registered = page.waitForResponse(
      (r) => runPath !== undefined && new URL(r.url()).pathname === runPath && r.request().method() === 'GET',
    )
    const cancellation = page.waitForResponse(
      (r) =>
        runPath !== undefined && new URL(r.url()).pathname === `${runPath}/cancel` && r.request().method() === 'POST',
    )
    await button('运行').click()
    await expect(split.getByText('等待中')).toBeVisible()
    expect((await registered).status()).toBe(200)
    cancelling = true
    // 短作业可能在按钮布局稳定前完成，登记后立即用键盘取消。
    await button('取消运行').press('Enter')
    await expect(button('配置节点')).toBeEnabled()
    await button('配置节点').click()
    await expect(dialog).toBeVisible()
    expect((await cancellation).status()).toBe(200)
    if (!execution) throw new Error('取消前未发送画布执行请求')
    const cancelled = await execution
    expect(cancelled.status()).toBe(409)
    expect(((await cancelled.json()) as { code: string }).code).toBe('ANALYSIS_CANCELLED')
    cancelling = false
    await button('应用').click()
    await expect(dialog).toHaveCount(0)
    await button('运行画布').click()
    await dialog.getByRole('textbox').fill('测试部门')
    await button('运行').click()
    await expect(split.getByText('已完成')).toBeVisible()
    await expect(page.getByRole('region', { name: '节点结果' })).toContainText('metric_0')
    await split.getByText('条件分流').click()
    await expect(page.getByRole('region', { name: '节点结果' }).getByRole('status')).toHaveText('无数据')
    await button('未匹配').click()
    await expect(page.getByRole('region', { name: '节点结果' }).locator('tbody td').first()).toBeVisible()
    await page.locator('.react-flow__node').getByText('分组汇总').click()
    const panel = page.getByRole('region', { name: '节点结果' })
    await expect(panel.getByRole('status')).toHaveText('无数据')
    await expect(panel).not.toContainText('已隐藏')
    await shot('空结果')
    await page.locator('.react-flow__node').getByText('读取数据集').click()
    const department = await page.getByRole('region', { name: '节点结果' }).locator('tbody td').first().innerText()
    await page.locator('.react-flow__node').getByText('分组汇总').click()
    await button('预览节点').click()
    await dialog.getByRole('textbox').fill(department)
    await button('运行').click()
    await expect(page.getByRole('region', { name: '节点结果' })).toContainText(department)
    await button('运行画布').click()
    await dialog.getByRole('textbox').fill(department)
    await button('运行').click()
    const chart = page.locator('.react-flow__node').filter({ hasText: '图表展示' })
    await chart.getByText('图表展示').click()
    await expect(panel.getByRole('img', { name: /汇总折线图/ })).toBeVisible({ timeout: 15000 })
    await button('查看数据表').click()
    await expect(panel.locator('tbody')).toContainText(department)
    await button('返回图表').click()
    await expect(panel.locator('canvas').first()).toBeVisible()
    await expect(panel.getByRole('img', { name: '汇总折线图 · total', exact: true })).toBeVisible()
    await expect(page.locator('.react-flow__edge')).toHaveCount(4)
    await expect(chart.getByText(/^耗时 .+ 毫秒$/)).toBeVisible()
    await expect(chart).toHaveAccessibleName(/耗时 .+ 毫秒.*为 /)
    await shot('图表与洞察')
    await chart.getByRole('button', { name: /定位来源节点/ }).click()
    await expect(panel.getByRole('heading', { name: /分组汇总/ })).toBeVisible()
    await button('适应画布').click()
    await button('图表').click()
    await expect(page.locator('[aria-label="节点结果"] canvas').first()).toBeVisible({ timeout: 15000 })
    await button('透视表').click()
    await expect(page.locator('[aria-label="透视表结果"] canvas').first()).toBeVisible({ timeout: 15000 })
    for (const theme of ['亮', '暗']) {
      if (theme === '暗') await button('切换至暗色模式').click()
      for (const width of [1440, 1280, 1024, 768, 390, 320]) {
        await page.setViewportSize({ width, height: 900 })
        await expect(page.getByRole('complementary', { name: '分析对话' })).toBeVisible()
        await expect
          .poll(() => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth))
          .toBeLessThanOrEqual(1)
        await expect
          .poll(() =>
            page.locator('.react-flow').evaluate((el) => {
              const area = el.getBoundingClientRect()
              return Array.from(el.querySelectorAll('.react-flow__node')).every((n) => {
                const r = n.getBoundingClientRect()
                return r.left >= area.left && r.right <= area.right
              })
            }),
          )
          .toBe(true)
        const workspace = await page.getByTestId('workspace-switcher-trigger').boundingBox()
        const assistant = await button('分析对话').boundingBox()
        if (!workspace || !assistant) throw new Error('未找到顶栏按钮')
        expect(workspace.x + workspace.width).toBeLessThanOrEqual(assistant.x)
        await shot(`${theme}-${String(width)}`)
      }
      await page.setViewportSize({ width: 1440, height: 900 })
    }
    await chart.getByText('图表展示').click()
    await page.setViewportSize({ width: 390, height: 900 })
    await expect(panel.locator('canvas').first()).toBeVisible()
    await expect.poll(() => panel.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await shot('窄屏暗色图表')
    await page.setViewportSize({ width: 1440, height: 900 })
    await button('画布与配方').click()
    await expect(dialog.getByText('部门统计配方')).toBeVisible()
    await expect(dialog.locator('tbody td').last()).toHaveCSS('position', 'sticky')
    await shot('配方库')
    await dialog.getByRole('button', { name: '协作' }).click()
    await expect(dialog.getByText('设置协作者')).toBeVisible()
    await button('保存授权').click()
    await expect(page.getByText('版本 2', { exact: true })).toBeVisible()
    await button('画布与配方').click()
    await dialog.getByRole('button', { name: '运行', exact: true }).click()
    await dialog.getByRole('textbox').fill(department)
    await button('运行').click()
    await expect(page.getByRole('region', { name: '节点结果' })).toContainText('metric_0')
    await chart.getByText('图表展示').click()
    await button('删除分支').click()
    await dialog.getByRole('button', { name: '删除', exact: true }).click()
    await expect(page.getByText('个人草稿已保存')).toBeVisible()
    await page.reload()
    await expect(page).toHaveURL(recipeUrl)
    await expect(page.getByRole('heading', { name: '部门统计配方' })).toBeVisible()
    await expect(page.locator('.react-flow__node')).toHaveCount(4)
    await expect(chart).toHaveCount(0)
    await button('丢弃个人草稿').click()
    await button('丢弃草稿').click()
    await expect(chart).toBeVisible()
    await button('新建').click()
    await expect(page).toHaveURL(/\/analysis\/canvas$/)
    await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), '员工分布')
    await expect(dialog).toHaveCount(0)
    await placeWithoutAttachment('条件分流')
    await add('分组汇总')
    await expect(dialog.getByText('仅按部门汇总')).toBeVisible()
    await button('应用').click()
    await add('图表展示')
    await button('应用').click()
    await button('预览节点').click()
    await expect(panel).toContainText('候选预览')
    await expect(panel).toContainText('个分组人数不足 5，已隐藏')
    await expect(panel.locator('canvas,table')).toHaveCount(0)
    await button('保存画布').click()
    await dialog.getByLabel('画布名称').fill('小样本验证')
    await button('保存').click()
    await button('运行画布').click()
    await expect(page.getByRole('region', { name: '节点结果' })).toContainText('个分组人数不足 5，已隐藏')
    await expect(page.locator('.react-flow__node').getByText(/人数不足/)).toHaveCount(2)
    await expect(panel.locator('canvas,table')).toHaveCount(0)
    await expect(panel.getByText('查看数据表')).toHaveCount(0)
    await shot('隐藏图表')
    await page.locator('.react-flow__node').getByText('读取数据集').click()
    await expect(page.getByRole('region', { name: '节点结果' })).toContainText('department_name · String')
    await expect(panel).not.toContainText('department_key')
    await expect(panel).not.toContainText('person_key')
    await expect(panel.locator('table')).toHaveCount(0)
    const addSource = async (name: string) => {
      await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), name)
      await expect(dialog).toHaveCount(0)
      await expect(library.getByRole('button', { name, exact: true })).toBeVisible()
    }
    for (const [operation, left] of [
      ['关联', '部门概况'],
      ['查维', '员工分布'],
    ] as const) {
      await button('新建').click()
      await addSource('部门对照')
      await addSource(left)
      if (operation === '查维') {
        await placeWithoutAttachment('关联')
        await placeWithoutAttachment('追加合并')
        await expect(library.getByRole('button', { name: left, exact: true })).toHaveAttribute('aria-pressed', 'true')
        await drop('筛选')
        await button('适应画布').click()
        const input = card('筛选').locator('[data-handleid="main"]')
        const sourcePort = (name: string) =>
          card('读取数据集').filter({ hasText: name }).locator('[data-handleid="output"]')
        await sourcePort(left).dragTo(input)
        await expect(graph.locator('.react-flow__edge')).toHaveCount(0)
        await expect(card('筛选')).toContainText('待连线')
        await sourcePort('部门对照').dragTo(input)
        await expect(card('筛选')).toContainText('待配置')
        const validated = page.waitForResponse(
          (r) =>
            r.url().endsWith('/analysis/draft/validate') &&
            r.request().postData()?.includes('"type":"output"') === true,
        )
        await library.getByRole('button', { name: '输出', exact: true }).click()
        expect((await validated).ok()).toBe(true)
        await expect(graph.locator('.react-flow__edge')).toHaveCount(2)
        await expect(card('输出')).toContainText('上游待配置')
        await expect(button('预览节点')).toBeDisabled()
        await shot('上游待配置')
        await button('撤销').click()
        await button('撤销').click()
        await button('撤销').click()
        await expect(card('筛选')).toHaveCount(0)
      }
      if (operation === '关联') {
        await drop(operation)
        await expect(graph.locator('.react-flow__edge')).toHaveCount(0)
        await button('适应画布').click()
        for (const [name, port] of [
          [left, 'left'],
          ['部门对照', 'right'],
        ] as const) {
          await card('读取数据集')
            .filter({ hasText: name })
            .locator('[data-handleid="output"]')
            .dragTo(card(operation).locator(`[data-handleid="${port}"]`))
        }
        await expect(graph.locator('.react-flow__edge')).toHaveCount(2)
        await card(operation).dblclick()
        await expect(dialog.getByRole('button', { name: /右表( |$)/ })).toContainText('部门对照')
      } else {
        await add(operation)
        await expect(dialog).toContainText('请先连接「右表」端口')
        await selectProOptionByText(page, dialog.getByRole('button', { name: /右表( |$)/ }), '部门对照')
      }
      await expect(dialog.getByRole('button', { name: /左表( |$)/ })).toContainText(left)
      await expect(dialog.getByRole('button', { name: /右表唯一键/ })).toContainText('name')
      await shot(`${operation}输入`)
      await button('应用').click()
      const combined = page.locator('.react-flow__node').filter({ hasText: operation })
      for (const port of ['left', 'right']) await expect(combined.locator(`[data-handleid="${port}"]`)).toHaveCount(1)
      if (operation === '查维') {
        await placeWithoutAttachment('输出')
        await add('分组汇总')
        await expect(dialog.getByText('仅按部门汇总')).toBeVisible()
        await button('应用').click()
      }
      await button('预览节点').click()
      await expect(panel).toContainText('候选预览')
      if (operation === '关联') await expect(panel.locator('tbody')).toContainText(department)
      else await expect(panel).toContainText('个分组人数不足 5，已隐藏')
      await button('保存画布').click()
      await dialog.getByLabel('画布名称').fill(`${operation}验证`)
      await button('保存').click()
      await expect(page.getByText('版本 1', { exact: true })).toBeVisible()
      await button('运行画布').click()
      if (operation === '关联') await expect(panel.locator('tbody')).toContainText(department)
      else await expect(panel).toContainText('个分组人数不足 5，已隐藏')
      await expect(panel).not.toContainText('_system_department')
      await shot(`${operation}结果`)
    }
    expect(errors).toEqual([])
  } catch (error) {
    await shot('失败')
    console.log(errors)
    throw error
  } finally {
    await ctx.close()
    await env.stop()
  }
})
