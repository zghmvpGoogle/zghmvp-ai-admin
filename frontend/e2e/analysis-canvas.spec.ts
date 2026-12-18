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
  const card = (name: string) =>
    graph
      .locator('.react-flow__node')
      .filter({ has: page.getByRole('button', { name: new RegExp(`^${name}(?: \\d+)?$`) }) })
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
    const setUiDensity = async (label: string) => {
      await page.getByTestId('tenant-current-employee').click()
      await page.getByRole('menuitem', { name: /界面密度/ }).click()
      await page.getByRole('menu', { name: '界面密度' }).locator('[data-key]').filter({ hasText: label }).click()
      await expect(page.getByRole('menu', { name: '界面密度' })).toBeHidden()
    }
    await go('数据集')
    await expect(button('新建数据集')).toHaveCSS('height', '32px')
    await setUiDensity('紧凑')
    await expect(button('新建数据集')).toHaveCSS('height', '26px')
    await setUiDensity('自动')
    await expect(button('新建数据集')).toHaveCSS('height', '32px')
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
    await expect(page).toHaveURL(/\/analysis\/canvas$/, { timeout: 15000 })
    await button('新建画布').click()
    await expect(page).toHaveURL(/\/analysis\/canvas\/new$/, { timeout: 15000 })
    await expect(graph).toContainText('从一个数据集开始分析', { timeout: 15000 })
    await button('分析对话').click()
    const history = page.getByRole('button', { name: /分析会话历史/ })
    await history.click()
    const option = page.getByRole('option', { name: /解读本次汇总结果/ })
    await option.click()
    await expect(history).toContainText('解读本次汇总结果')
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
      const aiRegion = page.getByRole('region', { name: '分析对话' })
      if (width < 1024) {
        // 视口缩窄至 <1024px 时由 ResizeObserver 自动收起右栏，再点顶栏「分析对话」手动展开。
        await expect(aiRegion).toBeHidden()
        await button('分析对话').click()
      }
      await expect(aiRegion).toBeVisible()
      await expect(page.getByRole('dialog', { name: '分析对话' })).toHaveCount(0)
      await history.click()
      await expect(option).toHaveAttribute('aria-selected', 'true')
      const time = await option.getByText(/\d{2}:09/).boundingBox()
      const check = await option.locator('.list-box-item__indicator').boundingBox()
      if (!time || !check) throw new Error('会话时间或选中标记不可见')
      expect(time.x + time.width).toBeLessThanOrEqual(check.x)
      await shot(`会话历史-${String(width)}`)
      await page.keyboard.press('Escape')
      await expect(option).toBeHidden()
      if (width < 1024) {
        await button('分析对话').click()
        await expect(aiRegion).toBeHidden()
      }
    }
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.unroute(`${conversations}?*`)
    await page.unroute(`${conversations}/${item.conversation_id}`)
    const stale = page.waitForResponse((response) => response.url().endsWith(stalePath))
    await page.goto(`/analysis/canvas?canvas_id=${staleId}`)
    expect((await stale).status()).toBe(404)
    await expect(page).toHaveURL(/\/analysis\/canvas\/new$/, { timeout: 15000 })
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
    await expect(dialog).toContainText('筛选 1：请双击节点完成配置')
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
    await expect(page.getByText(/检测到一份已失效的新建画布个人草稿/)).toBeVisible({ timeout: 15000 })
    await shot('工作流主页个人草稿不可用')
    await button('丢弃草稿').click()
    await dialog.getByRole('button', { name: '丢弃草稿' }).click()
    await expect(page.getByText('已丢弃未保存的新建画布草稿')).toBeVisible({ timeout: 15000 })
    await button('新建画布').click()
    await expect(library.getByRole('button', { name: /读取数据集/ })).toBeEnabled()
    await expect(page.getByText('从一个数据集开始分析')).toBeVisible()
    const search = library.getByRole('textbox', { name: '搜索节点' })
    const searchGroup = library.locator('.input-group').filter({ has: page.getByRole('textbox', { name: '搜索节点' }) })
    await expect(searchGroup).toHaveCSS('height', '26px')
    await setUiDensity('标准')
    await expect(searchGroup).toHaveCSS('height', '32px')
    await setUiDensity('自动')
    await expect(searchGroup).toHaveCSS('height', '26px')
    await search.fill('求平均')
    await expect(library.getByRole('button', { name: '分组汇总' })).toBeVisible()
    await expect(library.getByRole('button', { name: '排序' })).toHaveCount(0)
    await search.clear()
    await shot('空白画布')
    await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), '部门概况')
    await expect(dialog).toHaveCount(0)
    await expect(page.locator('.react-flow__node')).toHaveCount(1, { timeout: 15000 })
    const chat = page.getByRole('region', { name: '分析对话' })
    if (!(await chat.isVisible())) {
      await button('分析对话').click()
    }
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
    await expect(split.getByText(/\d+ 列 · 待运行/)).toHaveCount(2)
    await expect(page.getByText('个人草稿已保存')).toBeVisible()
    await page.reload()
    await expect(split).toBeVisible({ timeout: 15000 })
    await split.getByRole('button', { name: '预览条件分流 1的未匹配端口' }).click()
    await dialog.getByRole('textbox').fill('测试部门')
    await button('运行').click()
    await expect(page.getByText('候选预览 · 尚未正式保存')).toBeVisible()
    await expect(page.getByRole('region', { name: '节点结果' }).locator('tbody td').first()).toBeVisible()
    await expect(page.locator('.react-flow__node').getByText('已完成')).toHaveCount(2)
    await expect(page.locator('.react-flow__node').getByText('待运行', { exact: true })).toHaveCount(0)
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
    const input = card('输出').locator('[data-handleid="main"]')
    await split.locator('[data-handleid="matched"]').dragTo(input)
    await expect(page.locator('.react-flow__edge')).toHaveCount(2)
    await expect(card('输出')).toContainText(/\d+ 列 · 待运行/)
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
    await expect(page.locator('.react-flow__node')).toHaveCount(2)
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
    await expect(page).toHaveURL(/\/analysis\/canvas\/[a-f0-9-]{36}$/)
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
        await button('适应画布').click()
        // 分析对话已融入右侧属性面板 AI 页签，任何断点均不弹出全屏遮挡弹窗
        await expect(page.getByRole('dialog', { name: '分析对话' })).toHaveCount(0)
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
        if (width < 1024) {
          const aiRegion = page.getByRole('region', { name: '分析对话' })
          await expect(aiRegion).toBeHidden()
          await button('分析对话').click()
          await expect(aiRegion).toBeVisible()
          await expect(page.getByRole('dialog', { name: '分析对话' })).toHaveCount(0)
          await expect
            .poll(() => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth))
            .toBeLessThanOrEqual(1)
          await shot(`${theme}-对话面板-${String(width)}`)
          await button('分析对话').click()
          await expect(aiRegion).toBeHidden()
        }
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
    await dialog.getByRole('button', { name: '内部分享' }).click()
    await expect(dialog.getByText(/细粒度内部分享/)).toBeVisible()
    await expect(dialog.getByTestId('internal-share-boundary-notice')).toBeVisible()
    await selectProOptionByText(page, dialog.getByRole('button', { name: /分享主体类型/ }), '指定部门')
    await selectProOptionByText(page, dialog.getByRole('button', { name: /选择部门/ }), department)
    await dialog.getByTestId('internal-share-add-btn').click()
    await shot('细粒度内部分享弹窗')
    await dialog.getByTestId('internal-share-save-btn').click()
    await expect(page.getByText('版本 2', { exact: true })).toBeVisible()
    await button('画布与配方').click()
    await dialog.getByRole('button', { name: '运行', exact: true }).click()
    await dialog.getByRole('textbox').fill(department)
    await button('运行').click()
    await expect(page.getByRole('region', { name: '节点结果' })).toContainText('metric_0')
    await chart.getByText('图表展示').click()
    await button('删除节点').click()
    await expect(page.getByText('个人草稿已保存')).toBeVisible()
    await page.reload()
    await expect(page).toHaveURL(recipeUrl)
    await expect(page.getByRole('heading', { name: '部门统计配方' })).toBeVisible()
    await expect(page.locator('.react-flow__node')).toHaveCount(4)
    await expect(chart).toHaveCount(0)
    await page.getByRole('button', { name: /画布状态/ }).click()
    await button('丢弃个人草稿').click()
    await button('丢弃草稿').click()
    await expect(chart).toBeVisible()
    await button('新建').click()
    await expect(page).toHaveURL(/\/analysis\/canvas\/new$/)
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
    await expect(page.getByRole('region', { name: '节点结果' })).toContainText('department_name · 文本')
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

test('分析画布 · AI 代码编辑同步、坏草稿恢复、URL 切换、草稿直接运行、取消防重跑、分页回退与分支删除', async ({
  browser,
}, testInfo) => {
  test.setTimeout(360_000)
  const env = await startFullstackEnv({ dbPrefix: 'zghmvp_e2e_canvas_p0', startWorker: true })
  const ctx = await browser.newContext({
    baseURL: env.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const page = await ctx.newPage()
  const errors: string[] = []
  page.on('pageerror', (e) => errors.push(e.message))
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  const dialog = page.getByRole('dialog')
  const library = page.getByRole('complementary', { name: '节点库' })
  const graph = page.getByRole('region', { name: '分析计划' })
  const panel = page.getByRole('region', { name: '节点结果' })
  const card = (name: string) =>
    graph
      .locator('.react-flow__node')
      .filter({ has: page.getByRole('button', { name: new RegExp(`^${name}(?: \\d+)?$`) }) })
  const shot = async (name: string) => {
    await page.screenshot({ path: testInfo.outputPath(name + '.png'), fullPage: true, animations: 'disabled' })
  }
  try {
    const id = randomBytes(3).toString('hex')
    const alphaCode = `e2e_p0_a_${id}`
    const seed = await env.seedOrgAuthGoldenSample({ alphaCode, betaCode: `e2e_p0_b_${id}` })
    const password = `Test!P0Canvas#${id}`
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

    let ignoreExpectedCancel = false
    page.on('console', (m) => {
      if (m.type() === 'error') {
        if (ignoreExpectedCancel && m.location().url.endsWith('/execute') && m.text().includes('409')) return
        errors.push(m.text())
      }
    })

    const go = async (name: string) => {
      await clickSidebarMenuLink(page, '租户工作区导航', '数据分析', name)
    }

    // 准备一个超长名称数据集，顺带验证左栏三列防横向溢出
    const longDatasetName = '华东大区研发与产品联合年度绩效指标汇总基准数据集超长名称验证'
    await go('数据集')
    await button('新建数据集').click()
    await dialog.getByLabel('数据集名称').fill(longDatasetName)
    await selectProOptionByText(page, dialog.getByRole('button', { name: /来源/ }), '部门')
    await button('保存').click()
    await expect(page.locator('tbody')).toContainText(longDatasetName)

    await go('分析画布')
    await expect(page).toHaveURL(/\/analysis\/canvas$/, { timeout: 15000 })
    await button('新建画布').click()
    await expect(graph).toContainText('从一个数据集开始分析', { timeout: 15000 })

    // 1. 坏草稿恢复：未知节点类型进入可恢复态且保留页面工具栏，可丢弃损坏草稿自救
    let injectCorruptedDraft = true
    await page.route('**/api/v1/tenant/analysis/draft*', async (route) => {
      if (route.request().method() === 'GET' && injectCorruptedDraft) {
        await route.fulfill({
          json: {
            draft: {
              dataset_versions: {},
              definition: {
                schema_version: 2,
                nodes: [{ id: 'bad_1', type: 'unknown_legacy_node', config_version: 1, config: {} }],
                edges: [],
              },
            },
            revision: randomUUID(),
            conflict: false,
            unavailable: false,
          },
        })
        return
      }
      if (route.request().method() === 'DELETE' && injectCorruptedDraft) {
        injectCorruptedDraft = false
        await route.fulfill({ json: { draft: null, revision: null, conflict: false, unavailable: false } })
        return
      }
      await route.continue()
    })
    await page.reload()
    await expect(graph.getByText(/当前画布或草稿无法安全渲染/)).toBeVisible({ timeout: 15000 })
    await expect(button('新建')).toBeVisible()
    await expect(button('画布与配方')).toBeVisible()
    await shot('坏草稿可恢复界面')
    await graph.getByRole('button', { name: '丢弃损坏草稿' }).click()
    await dialog.getByRole('button', { name: '丢弃草稿' }).click()
    await expect(graph).toContainText('从一个数据集开始分析', { timeout: 15000 })
    await page.unroute('**/api/v1/tenant/analysis/draft*')

    // 2. 选择超长名称数据集，验证左栏 3 列无横向滚动条；同时保存两张画布用于 URL 切换和草稿直接运行
    await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), longDatasetName)
    await expect(card('读取数据集')).toBeVisible()
    await expect.poll(() => library.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await button('保存画布').click()
    await dialog.getByLabel('画布名称').fill('画布甲')
    await button('保存').click()
    await expect(page.getByText('版本 1', { exact: true })).toBeVisible({ timeout: 15000 })
    const canvasAId = new URL(page.url()).pathname.split('/').at(-1)
    if (!canvasAId || canvasAId === 'new') throw new Error('画布甲保存后缺少路径参数 canvasId')

    // 3. 删除分支确认：3 节点链测试「仅删此节点」保留下游待连线、撤销与「删除整条分支」
    await library.getByRole('button', { name: '输出', exact: true }).click()
    await expect(card('输出 1')).toBeVisible()
    await library.getByRole('button', { name: '输出', exact: true }).click()
    await expect(card('输出 2')).toBeVisible()
    await card('输出 1').click()
    await button('删除节点').click()
    await expect(dialog).toContainText('将一并删除的下游节点')
    await expect(dialog).toContainText('输出 2')
    await shot('删除分支影响范围')
    await dialog.getByRole('button', { name: '仅删此节点' }).click()
    await expect(card('输出')).toHaveCount(1)
    await expect(card('输出')).toContainText('待连线')
    await button('撤销').click()
    await expect(card('输出')).toHaveCount(2)
    await card('输出 1').click()
    await button('删除节点').click()
    await dialog.getByRole('button', { name: '删除整条分支' }).click()
    await expect(card('输出')).toHaveCount(0)

    // 4. AI 填入代码到 Monaco 并继续编辑，不清除提案，点击应用后发送 applied_local
    await card('读取数据集').click()
    await library.getByRole('button', { name: 'SQL', exact: true }).click()
    await card('SQL').dblclick()
    await expect(dialog.locator('.monaco-editor').first()).toBeVisible({ timeout: 20000 })
    // 节点配置弹窗不得出现普通业务表单中的坐标字段
    await expect(dialog.getByLabel(/水平位置|垂直位置/)).toHaveCount(0)

    const convId = randomUUID()
    const propId = randomUUID()
    const aiSql = 'SELECT name, COUNT(*) AS cnt FROM input GROUP BY name'
    const reviewActions: string[] = []
    await page.route('**/api/v1/tenant/ai/analysis/conversations', async (route) => {
      if (route.request().method() === 'POST') {
        await route.fulfill({
          status: 201,
          json: { conversation_id: convId, created_at: '2026-12-14T00:00:00Z' },
        })
        return
      }
      await route.continue()
    })
    await page.route(`**/api/v1/tenant/ai/analysis/conversations/${convId}/chat`, async (route) => {
      const body = route.request().postDataJSON() as { proposal?: { turn_id: string } }
      const turnId = body.proposal?.turn_id ?? 'turn-1'
      const chunks = [
        `data: ${JSON.stringify({ type: 'start', messageId: 'm-ai-1' })}\n\n`,
        `data: ${JSON.stringify({ type: 'data-analysis-proposal', data: { turn_id: turnId } })}\n\n`,
        `data: ${JSON.stringify({ type: 'finish' })}\n\n`,
        'data: [DONE]\n\n',
      ]
      await route.fulfill({
        status: 200,
        headers: {
          'Content-Type': 'text/event-stream',
          'x-vercel-ai-ui-message-stream': 'v1',
        },
        body: chunks.join(''),
      })
    })
    let proposalState: 'ready' | 'accepted' | 'applied_local' | 'cancelled' = 'ready'
    await page.route(`**/api/v1/tenant/analysis/proposals/${convId}`, async (route) => {
      const body = route.request().postDataJSON() as {
        action: string
        base: { draft: { definition: { nodes: Array<{ id: string; type: string; config: Record<string, unknown> }> } } }
      }
      reviewActions.push(body.action)
      const def = structuredClone(body.base.draft.definition)
      const sqlStep = def.nodes.find((n) => n.type === 'sql')
      if (sqlStep) {
        sqlStep.config = { sql: aiSql, code_source: 'ai_draft' }
      }
      if (body.action === 'accept' && proposalState === 'ready') {
        proposalState = 'accepted'
      } else if (body.action === 'applied_local' && proposalState === 'accepted') {
        proposalState = 'applied_local'
      } else if (body.action === 'cancel' && (proposalState === 'ready' || proposalState === 'accepted')) {
        proposalState = 'cancelled'
      }
      await route.fulfill({
        status: 200,
        json: {
          proposal_id: propId,
          state: proposalState,
          candidate: proposalState === 'ready' || proposalState === 'accepted' ? def : null,
          operation_count: 1,
          output_count: 1,
          column_count: 2,
        },
      })
    })

    await dialog.getByRole('button', { name: 'AI 起草' }).click()
    await dialog.getByRole('button', { name: '按维度统计数量' }).click()
    await expect(dialog.getByRole('button', { name: '填入编辑器' })).toBeVisible({ timeout: 15000 })
    await dialog.getByRole('button', { name: '填入编辑器' }).click()
    await expect(dialog.locator('.monaco-editor')).toContainText('SELECT name, COUNT(*) AS cnt')
    // 填入阶段不得提前发送 applied_local
    expect(reviewActions).not.toContain('applied_local')

    // 用户在 AI 填入后的 Monaco 编辑器中继续输入
    await dialog.locator('.monaco-editor .view-lines').click()
    await page.keyboard.press('End')
    await page.keyboard.type(' LIMIT 10')
    await expect(dialog.locator('.monaco-editor')).toContainText('SELECT name, COUNT(*) AS cnt')
    await expect(dialog.locator('.monaco-editor')).toContainText('LIMIT 10')
    await shot('AI填入并继续编辑')

    await dialog.getByRole('button', { name: '应用' }).click()
    await expect(dialog).toHaveCount(0)
    expect(reviewActions).toContain('applied_local')
    await expect(page.getByText('个人草稿已保存')).toBeVisible({ timeout: 15000 })

    await page.unroute('**/api/v1/tenant/ai/analysis/conversations')
    await page.unroute(`**/api/v1/tenant/ai/analysis/conversations/${convId}/chat`)
    await page.unroute(`**/api/v1/tenant/analysis/proposals/${convId}`)

    // 4b. Q2-06 复杂计划先确认卡片（含左右侧栏同时展开、亮暗双模式与 1080/1440 宽度零溢出检查）
    const planConvId = randomUUID()
    const planId = randomUUID()
    const planPropId = randomUUID()
    let receivedConfirmedPlanId: string | undefined
    await page.route('**/api/v1/tenant/ai/analysis/conversations', async (route) => {
      if (route.request().method() === 'POST') {
        await route.fulfill({
          status: 201,
          json: { conversation_id: planConvId, created_at: '2026-12-16T12:00:00Z' },
        })
        return
      }
      await route.continue()
    })
    await page.route(`**/api/v1/tenant/ai/analysis/conversations/${planConvId}/chat`, async (route) => {
      const body = route.request().postDataJSON() as {
        question?: string
        confirmed_plan_id?: string
        proposal?: { turn_id: string; draft: { dataset_versions?: Record<string, number> } }
      }
      const turnId = body.proposal?.turn_id ?? 'turn-plan-1'
      if (!body.confirmed_plan_id) {
        const sourceVersions = Object.fromEntries(
          Object.entries(body.proposal?.draft.dataset_versions ?? {}).map(([k, v]) => [`dataset:${k}`, v]),
        )
        const chunks = [
          `data: ${JSON.stringify({ type: 'start', messageId: 'm-plan-1' })}\n\n`,
          `data: ${JSON.stringify({
            type: 'data-analysis-plan-outline',
            data: {
              plan_id: planId,
              turn_id: turnId,
              status: 'pending',
              expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(),
              base_version: 1,
              plan_revision: null,
              source_versions: sourceVersions,
              complexity_reasons: ['包含去重清洗步骤，需先确认去重主键、保留排序依据及与筛选的执行顺序'],
              steps: [
                { step_no: 1, node_type: 'filter', action_label: '条件筛选', summary: '筛选区域等于「华东区」' },
                { step_no: 2, node_type: 'deduplicate', action_label: '按主键去重', summary: '按采集编号去重保留最新' },
                { step_no: 3, node_type: 'aggregate', action_label: '分组汇总', summary: '按品牌统计价格平均值' },
                { step_no: 4, node_type: 'sort', action_label: '结果排序', summary: '按汇总指标从高到低降序排列' },
              ],
              sources: [
                { source_code: 'D1', label: '采价数据集', source_kind: 'external', protected: false, version: 1 },
              ],
              field_bindings: [
                {
                  source_node_id: null,
                  dataset_id: null,
                  source_kind: 'external',
                  port: 'output',
                  field_id: 'brand',
                  column: 'brand',
                  label: '品牌',
                  role: 'dimension',
                  usage: 'group_by',
                },
              ],
              methodology_notes: ['先执行条件筛选，再按采集编号去重后等权计算各品牌平均价格。'],
              required_model_access_level: 'schema',
              risk_warnings: ['确认本方案仅授权生成画布工作副本改动提案，绝不替代正式保存或高危写入确认。'],
            },
          })}\n\n`,
          `data: ${JSON.stringify({
            type: 'data-analysis-answer',
            data: { run_id: randomUUID(), text: '请先确认复杂分析方案大纲。', status: 'plan_confirmation_required' },
          })}\n\n`,
          `data: ${JSON.stringify({ type: 'finish' })}\n\n`,
          'data: [DONE]\n\n',
        ]
        await route.fulfill({
          status: 200,
          headers: { 'Content-Type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' },
          body: chunks.join(''),
        })
        return
      }
      receivedConfirmedPlanId = body.confirmed_plan_id
      expect(body.question).toBe('确认分析方案并生成提案')
      const chunks = [
        `data: ${JSON.stringify({ type: 'start', messageId: 'm-plan-2' })}\n\n`,
        `data: ${JSON.stringify({ type: 'data-analysis-proposal', data: { proposal_id: planPropId, turn_id: turnId, base_version: 1 } })}\n\n`,
        `data: ${JSON.stringify({
          type: 'data-analysis-answer',
          data: { run_id: randomUUID(), text: '已按确认方案生成待审阅提案。', status: 'answered' },
        })}\n\n`,
        `data: ${JSON.stringify({ type: 'finish' })}\n\n`,
        'data: [DONE]\n\n',
      ]
      await route.fulfill({
        status: 200,
        headers: { 'Content-Type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' },
        body: chunks.join(''),
      })
    })
    await page.route(`**/api/v1/tenant/analysis/proposals/${planConvId}`, async (route) => {
      const body = route.request().postDataJSON() as {
        base: {
          draft: {
            definition: {
              nodes: Array<{ id: string; type: string; config: Record<string, unknown> }>
              edges: Array<Record<string, unknown>>
            }
          }
        }
      }
      const def = structuredClone(body.base.draft.definition)
      const rootNode = def.nodes.at(0)
      if (rootNode) {
        def.nodes.push({ id: 'ai_out_q206', type: 'output', config_version: 1, config: { display: 'table' } } as never)
        def.edges.push({
          id: 'ai_edge_q206',
          source: rootNode.id,
          source_port: 'output',
          target: 'ai_out_q206',
          target_port: 'main',
          ordinal: 0,
        })
      }
      await route.fulfill({
        status: 200,
        json: {
          proposal_id: planPropId,
          state: 'ready',
          candidate: def,
          operation_count: 2,
          output_count: 1,
          column_count: 2,
        },
      })
    })

    const chatToggle = page.getByRole('button', { name: '分析对话' })
    const chatDrawer = page.getByRole('region', { name: '分析对话' })
    if (!(await chatDrawer.isVisible())) {
      await chatToggle.click()
    }
    await expect(chatDrawer).toBeVisible({ timeout: 10000 })
    await chatDrawer.getByTestId('ai-sender-input').fill('只看华东区按采集编号去重后统计各品牌平均价格并降序')
    await chatDrawer.getByTestId('ai-sender-input').press('Enter')
    const planCard = chatDrawer.getByRole('region', { name: '分析方案确认卡片' })
    await expect(planCard).toBeVisible({ timeout: 15000 })
    await expect(planCard).toContainText('待确认分析方案')
    await expect(planCard).toContainText('预计模型访问档位：结构')
    await expect(planCard).toContainText('按主键去重')
    await expect(chatDrawer.getByRole('region', { name: '画布改动提案' })).toHaveCount(0)

    // 亮色 1440px 与暗色 1080px（左右侧栏同时展开）视觉截图与零横向溢出检查
    for (const width of [1440, 1080]) {
      await page.setViewportSize({ width, height: 900 })
      if (width === 1080) await page.getByRole('button', { name: '切换至暗色模式' }).click()
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
      await shot(`q2-06-plan-outline-${String(width)}`)
    }
    await page.getByRole('button', { name: '切换至亮色模式' }).click()
    await page.setViewportSize({ width: 1440, height: 900 })

    // 点击「确认方案并生成提案」→ 校验 confirmed_plan_id 与固定确认短语，卡片转已确认并出现差异提案卡
    await planCard.getByRole('button', { name: '确认方案并生成提案' }).click()
    await expect(planCard).toContainText('已确认分析方案', { timeout: 15000 })
    expect(receivedConfirmedPlanId).toBe(planId)
    await expect(chatDrawer.getByRole('region', { name: '画布改动提案' })).toBeVisible({ timeout: 15000 })

    await chatToggle.click()
    await page.unroute('**/api/v1/tenant/ai/analysis/conversations')
    await page.unroute(`**/api/v1/tenant/ai/analysis/conversations/${planConvId}/chat`)
    await page.unroute(`**/api/v1/tenant/analysis/proposals/${planConvId}`)

    // 4c. Q2-07 多轮上下文状态条、口径澄清续接与亮暗双视口零横向溢出检查
    const ctxConvId = randomUUID()
    let ctxTurn = 0
    await page.route('**/api/v1/tenant/ai/analysis/conversations', async (route) => {
      if (route.request().method() === 'POST') {
        await route.fulfill({
          status: 201,
          json: { conversation_id: ctxConvId, created_at: '2026-12-16T12:05:00Z' },
        })
        return
      }
      await route.continue()
    })
    await page.route(`**/api/v1/tenant/ai/analysis/conversations/${ctxConvId}/chat`, async (route) => {
      ctxTurn += 1
      const body = route.request().postDataJSON() as {
        question?: string
        proposal?: { turn_id?: string; draft?: { dataset_versions?: Record<string, number> } }
      }
      if (ctxTurn === 1) {
        const chunks = [
          `data: ${JSON.stringify({ type: 'start', messageId: 'm-ctx-1' })}\n\n`,
          `data: ${JSON.stringify({
            type: 'data-analysis-clarification',
            data: {
              status: 'clarification_needed',
              reason_code: 'missing_denominator',
              missing_items: ['分组维度', '比率分母全集字段'],
              clarification_questions: ['请明确分组维度与目标门店分母字段。'],
              available_dimensions: [
                {
                  source_node_id: null,
                  dataset_id: null,
                  source_kind: 'external',
                  port: 'output',
                  field_id: 'city',
                  column: 'city',
                  label: '城市',
                  role: 'dimension',
                  usage: 'available_dimension',
                },
              ],
              available_measures: [
                {
                  source_node_id: null,
                  dataset_id: null,
                  source_kind: 'external',
                  port: 'output',
                  field_id: 'target_stores',
                  column: 'target_stores',
                  label: '目标门店数',
                  role: 'measure',
                  usage: 'available_measure',
                },
              ],
            },
          })}\n\n`,
          `data: ${JSON.stringify({
            type: 'data-analysis-context',
            data: {
              turn_count: 1,
              inherited_from_previous: false,
              active_summary: ['待澄清口径：门店覆盖率', '待补充：分组维度、比率分母全集字段'],
              pending_clarification_reason: 'missing_denominator',
              context_invalidated_reason: null,
            },
          })}\n\n`,
          `data: ${JSON.stringify({
            type: 'data-analysis-answer',
            data: {
              run_id: randomUUID(),
              text: '请先补充覆盖率的分组维度与分母字段。',
              status: 'clarification_needed',
            },
          })}\n\n`,
          `data: ${JSON.stringify({ type: 'finish' })}\n\n`,
          'data: [DONE]\n\n',
        ]
        await route.fulfill({
          status: 200,
          headers: { 'Content-Type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' },
          body: chunks.join(''),
        })
        return
      }
      expect(body.proposal?.turn_id).toBeTruthy()
      const sourceVersions = Object.fromEntries(
        Object.entries(body.proposal?.draft?.dataset_versions ?? {}).map(([k, v]) => [`dataset:${k}`, v]),
      )
      const chunks = [
        `data: ${JSON.stringify({ type: 'start', messageId: 'm-ctx-2' })}\n\n`,
        `data: ${JSON.stringify({
          type: 'data-analysis-plan-outline',
          data: {
            plan_id: randomUUID(),
            turn_id: body.proposal?.turn_id ?? 'turn-ctx-2',
            status: 'pending',
            expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(),
            base_version: 1,
            plan_revision: null,
            source_versions: sourceVersions,
            complexity_reasons: ['包含比率后计算步骤，需先确认分子、分母口径及重复采集风险'],
            steps: [
              {
                step_no: 1,
                node_type: 'aggregate',
                action_label: '分组汇总',
                summary: '按城市统计记录数与目标门店数求和',
              },
              { step_no: 2, node_type: 'post_calc', action_label: '比率计算', summary: '计算分子与分母比值' },
            ],
            sources: [
              { source_code: 'D1', label: '采价数据集', source_kind: 'external', protected: false, version: 1 },
            ],
            field_bindings: [],
            methodology_notes: ['分子采用记录计数，分母采用目标门店数求和。'],
            required_model_access_level: 'schema',
            risk_warnings: ['若原始表含重复采集会导致分子虚高，请先确认是否按采集编号去重。'],
          },
        })}\n\n`,
        `data: ${JSON.stringify({
          type: 'data-analysis-context',
          data: {
            turn_count: 2,
            inherited_from_previous: true,
            active_summary: ['分组：城市', '比值：记录计数 / 目标门店数'],
            pending_clarification_reason: null,
            context_invalidated_reason: null,
          },
        })}\n\n`,
        `data: ${JSON.stringify({
          type: 'data-analysis-answer',
          data: {
            run_id: randomUUID(),
            text: '已承接上轮口径并生成覆盖率待确认方案。',
            status: 'plan_confirmation_required',
          },
        })}\n\n`,
        `data: ${JSON.stringify({ type: 'finish' })}\n\n`,
        'data: [DONE]\n\n',
      ]
      await route.fulfill({
        status: 200,
        headers: { 'Content-Type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' },
        body: chunks.join(''),
      })
    })

    await chatToggle.click()
    await expect(chatDrawer).toBeVisible({ timeout: 10000 })
    await chatDrawer.getByRole('button', { name: '新对话', exact: true }).click()
    await chatDrawer.getByTestId('ai-sender-input').fill('门店覆盖率')
    await chatDrawer.getByTestId('ai-sender-input').press('Enter')

    const clarCard = chatDrawer.getByRole('region', { name: '口径澄清' })
    await expect(clarCard).toBeVisible({ timeout: 15000 })
    const ctxBanner = chatDrawer.getByRole('region', { name: '多轮分析上下文' })
    await expect(ctxBanner).toBeVisible({ timeout: 15000 })
    await expect(ctxBanner).toContainText('待补充口径')

    await clarCard.getByRole('button', { name: '城市' }).click()
    await clarCard.getByRole('button', { name: '目标门店数' }).click()
    await expect(chatDrawer.getByTestId('ai-sender-input')).toHaveValue('按 city 统计，分母用 target_stores')
    await chatDrawer.getByTestId('ai-sender-input').press('Enter')

    await expect(ctxBanner).toContainText('已承接上轮', { timeout: 15000 })
    await expect(ctxBanner).toContainText('比值：记录计数 / 目标门店数')
    await expect(chatDrawer.getByRole('region', { name: '分析方案确认卡片' })).toContainText('比率计算')

    for (const width of [1440, 1080]) {
      await page.setViewportSize({ width, height: 900 })
      if (width === 1080) await page.getByRole('button', { name: '切换至暗色模式' }).click()
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
      await shot(`q2-07-multi-turn-context-${String(width)}`)
    }
    await page.getByRole('button', { name: '切换至亮色模式' }).click()
    await page.setViewportSize({ width: 1440, height: 900 })
    await chatDrawer.getByRole('button', { name: '新对话', exact: true }).click()
    await expect(chatDrawer.getByRole('region', { name: '多轮分析上下文' })).toHaveCount(0)

    await chatToggle.click()
    await page.unroute('**/api/v1/tenant/ai/analysis/conversations')
    await page.unroute(`**/api/v1/tenant/ai/analysis/conversations/${ctxConvId}/chat`)

    // 5. 画布库直接运行已有个人草稿：正式版运行 + 提示未恢复草稿 + 恢复后继续编辑无 409
    await button('新建').click()
    await dialog.getByRole('button', { name: '继续切换' }).click()
    await expect(graph).toContainText('从一个数据集开始分析', { timeout: 15000 })

    // 创建第二张画布「画布乙」用于 URL 切换与前进后退
    await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), longDatasetName)
    await button('保存画布').click()
    await dialog.getByLabel('画布名称').fill('画布乙')
    await button('保存').click()
    await expect(page.getByText('版本 1', { exact: true })).toBeVisible({ timeout: 15000 })
    const canvasBId = new URL(page.url()).pathname.split('/').at(-1)
    if (!canvasBId || canvasBId === 'new') throw new Error('画布乙保存后缺少路径参数 canvasId')

    // 从画布库直接运行「画布甲」（带有刚保存的 SQL 个人草稿）
    await button('画布与配方').click()
    const rowA = dialog.getByRole('row').filter({ hasText: '画布甲' })
    await rowA.getByRole('button', { name: '运行', exact: true }).click()
    await expect(page.getByRole('heading', { name: '画布甲' })).toBeVisible({ timeout: 15000 })
    await expect(page.getByText(/检测到您有一份未恢复的个人草稿/)).toBeVisible({ timeout: 15000 })
    await shot('画布库直接运行含个人草稿')
    await button('恢复个人草稿').click()
    await expect(card('SQL')).toBeVisible()
    // 恢复后继续编辑并自动保存，不应触发 409 草稿/版本冲突（作用域限定在画布状态与告警，避免误命中工具栏「冲突合并」按钮及 Monaco 空无障碍容器）
    await library.getByRole('button', { name: '输出', exact: true }).click()
    await expect(page.getByText('个人草稿已保存')).toBeVisible({ timeout: 15000 })
    await expect(page.getByRole('region', { name: '画布状态' }).getByRole('alert')).toHaveCount(0)
    await expect(page.getByRole('alert').filter({ hasText: /冲突|未同步|无法同步|已有更新|未覆盖新版本/ })).toHaveCount(
      0,
    )
    await expect(page.getByText(/版本冲突|草稿已有更新|未覆盖新版本|无法同步个人草稿/)).toHaveCount(0)
    await page.getByRole('button', { name: /画布状态/ }).click()
    await button('丢弃个人草稿').click()
    await dialog.getByRole('button', { name: '丢弃草稿' }).click()
    await expect(card('SQL')).toHaveCount(0)

    // 6. 路径路由、旧 ?canvas_id= 重定向、浏览器后退与工作流主页（Hub）联动
    await page.goto(`/analysis/canvas/?canvas_id=${canvasBId}`)
    await expect(page).toHaveURL(new RegExp(`/analysis/canvas/${canvasBId}$`), { timeout: 15000 })
    await expect(page.getByRole('heading', { name: '画布乙' })).toBeVisible({ timeout: 15000 })
    await page.goto(`/analysis/canvas/${canvasAId}`)
    await expect(page.getByRole('heading', { name: '画布甲' })).toBeVisible({ timeout: 15000 })
    await page.goBack()
    await expect(page.getByRole('heading', { name: '画布乙' })).toBeVisible({ timeout: 15000 })
    await page.getByRole('button', { name: '返回画布列表' }).click()
    await expect(page).toHaveURL(/\/analysis\/canvas$/, { timeout: 15000 })
    await expect(page.getByText('画布甲')).toBeVisible({ timeout: 15000 })
    await expect(page.getByText('画布乙')).toBeVisible({ timeout: 15000 })
    await shot('工作流主页卡片视图')

    // 7. 取消后立即重跑防护（cancelling 过渡态）与分页回退（ResultTable 行数变少自动回第 1 页）
    await page.getByRole('button', { name: '打开画布：画布甲' }).click()
    await expect(page).toHaveURL(new RegExp(`/analysis/canvas/${canvasAId}$`), { timeout: 15000 })
    await expect(page.getByRole('heading', { name: '画布甲' })).toBeVisible({ timeout: 15000 })

    let releaseCancel!: () => void
    const cancelGate = new Promise<void>((resolve) => {
      releaseCancel = resolve
    })
    let runCount = 0
    await page.route('**/api/v1/tenant/analysis/runs/*/cancel', async (route) => {
      const parts = new URL(route.request().url()).pathname.split('/')
      const runId = parts.at(-2) ?? randomUUID()
      await cancelGate
      await route.fulfill({
        status: 200,
        json: { run_id: runId, state: 'cancelled', nodes: [], error_code: null },
      })
    })
    await page.route(`**/api/v1/tenant/analysis/canvases/${canvasAId}/execute`, async (route) => {
      runCount += 1
      const body = route.request().postDataJSON() as { run_id: string }
      const runId = body.run_id
      if (runCount === 1) {
        // 首次运行保持挂起，触发取消后验证「正在取消…」禁用过渡态
        ignoreExpectedCancel = true
        await cancelGate
        await route.fulfill({
          status: 409,
          json: { code: 'ANALYSIS_CANCELLED', message: '运行已取消', detail: null },
        })
        return
      }
      const rowTotal = runCount === 2 ? 60 : 5
      const rows = Array.from({ length: rowTotal }, (_, idx) => ({
        name: `部门_${String(idx + 1).padStart(2, '0')}`,
      }))
      const frames = [
        {
          type: 'port',
          run_id: runId,
          node: {
            node_id: 'root',
            port: 'output',
            columns: { name: 'String' },
            rows,
            row_count: rowTotal,
            dimensions: ['name'],
            suppressed: false,
            small_groups: 0,
            min_group_size: 5,
            schema_only: false,
            protected_display: null,
          },
        },
        {
          type: 'done',
          run_id: runId,
          candidate: false,
          ports: [{ node_id: 'root', port: 'output', evidence: null }],
          status: {
            run_id: runId,
            state: 'succeeded',
            nodes: [{ node_id: 'root', state: 'succeeded', duration_ms: 8 }],
          },
        },
      ]
      await route.fulfill({
        status: 200,
        headers: { 'Content-Type': 'application/x-ndjson' },
        body: frames.map((f) => JSON.stringify(f) + '\n').join(''),
      })
    })

    await button('运行画布').click()
    await expect(button('取消运行')).toBeVisible({ timeout: 10000 })
    await button('取消运行').click()
    await expect(page.getByRole('button', { name: /正在取消/ })).toBeDisabled()
    await expect(page.getByRole('button', { name: '运行画布' })).toHaveCount(0)
    releaseCancel()
    await expect(button('运行画布')).toBeEnabled({ timeout: 10000 })
    ignoreExpectedCancel = false

    // 取消完成后立即重跑：返回 60 行（2 页），翻到第 2 页后再重跑返回 5 行，自动回退到第 1 页
    await button('运行画布').click()
    await expect(panel.locator('tbody')).toContainText('部门_01', { timeout: 10000 })
    await panel.getByText('下一页').click()
    await expect(panel.locator('tbody')).toContainText('部门_51')

    await button('运行画布').click()
    await expect(panel.locator('tbody')).toContainText('部门_01', { timeout: 10000 })
    await expect(panel.locator('tbody')).not.toContainText('部门_51')
    await shot('分页回退验证')

    // 7. BL-016 & BL-023：全屏专注模式、左右侧栏拖拽调宽、缩放自动密度（保留手动优先）与多视口/亮暗模式零溢出
    await page.setViewportSize({ width: 1440, height: 900 })
    const canvasRoot = page.getByTestId('canvas-page-root')
    const fullscreenToggle = page.getByTestId('canvas-fullscreen-toggle')
    await expect(canvasRoot).toHaveAttribute('data-canvas-fullscreen', 'false')

    await fullscreenToggle.click()
    await expect(canvasRoot).toHaveAttribute('data-canvas-fullscreen', 'true')
    await expect(fullscreenToggle).toHaveAttribute('aria-pressed', 'true')
    const fsBox = await canvasRoot.boundingBox()
    expect(fsBox?.width).toBeGreaterThanOrEqual(1430)
    expect(fsBox?.height).toBeGreaterThanOrEqual(890)
    // 验证全屏覆盖时背景导航被 inert 隔离、Tab 焦点不会落到壳层导航
    const shellInertCheck = await page.evaluate(() => {
      const topHeader = document.querySelector('header')
      return topHeader instanceof HTMLElement ? topHeader.inert : false
    })
    expect(shellInertCheck).toBe(true)
    await shot('全屏专注模式')

    await page.keyboard.press('Escape')
    await expect(canvasRoot).toHaveAttribute('data-canvas-fullscreen', 'false')

    // 左右侧栏真实鼠标指针拖拽调宽 + 1024px 中等宽屏保留可操作中央画布 + 刷新持久化校验
    const leftAside = page.locator('#canvas-library')
    const leftHandle = page.getByTestId('canvas-left-resize-handle')
    await expect(leftHandle).toBeVisible()
    const leftBefore = Math.round((await leftAside.boundingBox())?.width ?? 0)
    const leftHandleBox = await leftHandle.boundingBox()
    if (!leftHandleBox) throw new Error('左侧侧栏拖拽手柄未渲染有效边界')
    await page.mouse.move(leftHandleBox.x + leftHandleBox.width / 2, leftHandleBox.y + 120)
    await page.mouse.down()
    await page.mouse.move(leftHandleBox.x + leftHandleBox.width / 2 + 54, leftHandleBox.y + 120, { steps: 6 })
    await page.mouse.up()
    await expect
      .poll(async () => Math.round((await leftAside.boundingBox())?.width ?? 0))
      .toBeGreaterThanOrEqual(leftBefore + 48)
    const leftAfterDrag = Math.round((await leftAside.boundingBox())?.width ?? 0)

    const rightAside = page.locator('#canvas-inspector')
    if (await rightAside.isHidden()) {
      await page.getByRole('button', { name: '展开属性面板' }).click()
    }
    const rightHandle = page.getByTestId('canvas-right-resize-handle')
    await expect(rightHandle).toBeVisible()
    const rightBefore = Math.round((await rightAside.boundingBox())?.width ?? 0)
    const rightHandleBox = await rightHandle.boundingBox()
    if (!rightHandleBox) throw new Error('右侧侧栏拖拽手柄未渲染有效边界')
    await page.mouse.move(rightHandleBox.x + rightHandleBox.width / 2, rightHandleBox.y + 120)
    await page.mouse.down()
    await page.mouse.move(rightHandleBox.x + rightHandleBox.width / 2 - 64, rightHandleBox.y + 120, { steps: 6 })
    await page.mouse.up()
    await expect
      .poll(async () => Math.round((await rightAside.boundingBox())?.width ?? 0))
      .toBeGreaterThanOrEqual(rightBefore + 56)
    const rightAfterDrag = Math.round((await rightAside.boundingBox())?.width ?? 0)

    // 验证 localStorage 仅存纯数值偏好且重载后恢复
    const persisted = await page.evaluate(() => window.localStorage.getItem('zghmvp:ui:canvas-panel-widths:v1'))
    if (!persisted) throw new Error('侧栏宽度偏好未持久化至 localStorage')
    const parsedWidths = JSON.parse(persisted) as { left: number; right: number }
    expect(parsedWidths.left).toBe(leftAfterDrag)
    expect(parsedWidths.right).toBe(rightAfterDrag)

    // 1024px 中等宽屏下，即使左右侧栏都展开且调宽，中央画布仍留出 >= 360px 可操作空间
    await page.setViewportSize({ width: 1024, height: 820 })
    await expect
      .poll(async () => Math.round((await page.locator('section[aria-label="分析计划"]').boundingBox())?.width ?? 0))
      .toBeGreaterThanOrEqual(356)
    await page.setViewportSize({ width: 1440, height: 900 })

    // 缩放自动密度：缩小进入简洁，放大进入详细；手动点选简洁后继续放大仍保持简洁
    const densitySwitcher = page.getByTestId('canvas-density-switcher')
    const firstNodeCard = page.locator('[data-density]').first()
    await expect(firstNodeCard).toBeVisible()
    await densitySwitcher.getByTestId('density-auto').click()
    await expect(densitySwitcher.getByTestId('density-auto')).toHaveAttribute('aria-pressed', 'true')

    const zoomOutBtn = page.getByRole('button', { name: '缩小' })
    const zoomInBtn = page.getByRole('button', { name: '放大' })
    for (let i = 0; i < 6; i += 1) {
      await zoomOutBtn.click()
    }
    await expect(firstNodeCard).toHaveAttribute('data-density', 'compact', { timeout: 10000 })

    for (let i = 0; i < 10; i += 1) {
      await zoomInBtn.click()
    }
    await expect(firstNodeCard).toHaveAttribute('data-density', 'detailed', { timeout: 10000 })

    await densitySwitcher.getByTestId('density-compact').click()
    await expect(firstNodeCard).toHaveAttribute('data-density', 'compact')
    await zoomInBtn.click()
    await zoomInBtn.click()
    await expect(firstNodeCard).toHaveAttribute('data-density', 'compact')

    // 8. BL-022 & BL-027：手工建表粘贴零落盘绑定、真实节点预览 + 公式自动补全、实时签名高亮与函数帮助面板（严禁条件跳过）
    await page.unroute(`**/api/v1/tenant/analysis/canvases/${canvasAId}/execute`)
    const manualBtn = page.getByRole('button', { name: '手工建表 / 粘贴数据' })
    await expect(manualBtn).toBeVisible()
    await manualBtn.click()
    const manualDialog = page.getByRole('dialog')
    await expect(manualDialog).toBeVisible({ timeout: 10000 })
    await expect(manualDialog.getByRole('heading', { name: /手工建表与剪贴板粘贴/ })).toBeVisible()

    await manualDialog.getByRole('button', { name: /从剪贴板批量粘贴/ }).click()
    await manualDialog.getByLabel('粘贴表格文本（TSV 或 CSV）').fill('城市\t销售额\n上海\t120\n北京\t95\n深圳\t160')
    await manualDialog.getByRole('button', { name: '解析并覆盖网格' }).click()
    await manualDialog.getByRole('button', { name: /校验结构并识别列类型/ }).click()
    await expect(manualDialog.getByText('安全解析通过')).toBeVisible({ timeout: 15000 })
    await expect(manualDialog.getByText('推断：数值')).toBeVisible()
    await shot('第7批手工建表结构识别')
    await manualDialog.getByRole('button', { name: '绑定为临时分析表（零落盘）' }).click()
    await expect(manualDialog).toBeHidden({ timeout: 10000 })
    await expect(graph.getByText(/已新增手工临时表格节点（零落盘/)).toBeVisible({ timeout: 10000 })

    // 对刚绑定的手工临时表节点执行真实隔离预览，严格断言粘贴行数据完整渲染
    const previewManualBtn = rightAside.getByRole('button', { name: '预览此节点' })
    await expect(previewManualBtn).toBeVisible({ timeout: 10000 })
    await previewManualBtn.click()
    await expect(panel.locator('tbody')).toContainText('上海', { timeout: 15000 })
    await expect(panel.locator('tbody')).toContainText('160')

    // 通过左侧节点库搜索显式选择「公式」节点，严格断言自动补全、实时参数高亮与函数帮助面板
    const libSearch = leftAside.getByLabel('搜索节点')
    await expect(libSearch).toBeVisible()
    await libSearch.fill('公式')
    const formulaLibBtn = leftAside.getByRole('button', { name: '公式', exact: true })
    await expect(formulaLibBtn).toBeVisible({ timeout: 5000 })
    await formulaLibBtn.click()

    const formulaInput = rightAside.getByLabel('公式', { exact: true })
    await expect(formulaInput).toBeVisible({ timeout: 10000 })
    await formulaInput.click()
    await formulaInput.fill('')
    await formulaInput.pressSequentially('co')
    await expect(page.getByRole('listbox', { name: '公式补全建议' })).toBeVisible({ timeout: 5000 })
    await formulaInput.press('Enter')
    await expect(formulaInput).toHaveValue('coalesce()')
    await expect(page.getByTestId('formula-signature-help')).toContainText('当前参数：主值')
    await rightAside.getByRole('button', { name: /函数参考/ }).click()
    await expect(page.getByTestId('formula-help-panel')).toBeVisible()
    await expect(page.getByTestId('formula-help-panel')).toContainText('coalesce(discount_price, list_price)')
    await shot('第7批公式补全与函数参考')
    await leftAside.getByRole('button', { name: '清空节点搜索' }).click()

    // 暗色主题与 390px 窄视口验证：无横向溢出、窄视口自动隐藏左右拖拽手柄
    await page.evaluate(() => {
      document.documentElement.classList.add('dark')
    })
    await page.setViewportSize({ width: 390, height: 844 })
    await expect(leftHandle).toBeHidden()
    await expect(rightHandle).toBeHidden()
    const mobileOverflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    )
    expect(mobileOverflow).toBeLessThanOrEqual(2)
    await page.evaluate(() => {
      document.documentElement.classList.remove('dark')
    })
    await page.setViewportSize({ width: 1280, height: 860 })

    expect(errors).toEqual([])
  } catch (error) {
    await shot('P0P1失败')
    console.log(errors)
    throw error
  } finally {
    await ctx.close()
    await env.stop()
  }
})
