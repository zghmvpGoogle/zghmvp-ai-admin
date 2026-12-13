import { randomBytes } from 'node:crypto'
import { test, expect } from '@playwright/test'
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
  let cancelling = false
  page.on('pageerror', (e) => errors.push(e.message))
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  const dialog = page.getByRole('dialog')
  const library = page.getByRole('complementary', { name: '节点库' })
  const add = async (name: string) => {
    await library.getByRole('button', { name, exact: true }).click()
    await expect(dialog).toBeVisible()
  }
  const shot = async (name: string) => {
    await page.screenshot({ path: testInfo.outputPath(name + '.png'), fullPage: true })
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
    await go('分析画布')
    await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), '临时部门')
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
    await button('应用').click()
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
    await expect(page.getByText('请连接输入端口', { exact: true })).toBeVisible()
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
    await expect(page.locator('.react-flow__node')).toHaveCount(2)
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
    await expect(page.locator('.react-flow__node')).toHaveCount(5)
    await button('自动布局').click()
    const viewport = page.locator('.react-flow__viewport')
    const transform = () => viewport.evaluate((el) => getComputedStyle(el).transform)
    await expect(button('配置节点')).toBeEnabled()
    // 自动布局会在下一帧适配视口。先确认五个节点完整可见，再测量手动缩放。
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
    await button('放大').click()
    await expect.poll(transform).not.toBe(fitted)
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
    await button('运行画布').click()
    await dialog.getByRole('textbox').fill('测试部门')
    const cancelled = page.waitForResponse((r) => r.url().endsWith('/execute'))
    await button('运行').click()
    await expect(split.getByText('等待中')).toBeVisible()
    cancelling = true
    // 短作业可能在按钮布局稳定前完成，出现等待状态时立即用键盘取消。
    await button('取消运行').press('Enter')
    await expect(button('配置节点')).toBeEnabled()
    await button('配置节点').click()
    await expect(dialog).toBeVisible()
    expect(((await (await cancelled).json()) as { code: string }).code).toBe('ANALYSIS_CANCELLED')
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
    await button('新建').click()
    await selectProOptionByText(page, library.getByRole('button', { name: /读取数据集/ }), '员工分布')
    await button('应用').click()
    await expect(library.getByRole('button', { name: '条件分流' })).toBeDisabled()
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
      await button('应用').click()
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
        await expect(library.getByRole('button', { name: '关联', exact: true })).toBeDisabled()
        await expect(library.getByRole('button', { name: '追加合并' })).toBeDisabled()
      }
      await add(operation)
      await expect(dialog.getByRole('button', { name: /左表( |$)/ })).toContainText(left)
      await selectProOptionByText(page, dialog.getByRole('button', { name: /右表( |$)/ }), '部门对照')
      await expect(dialog.getByRole('button', { name: /右表唯一键/ })).toContainText('name')
      await shot(`${operation}输入`)
      await button('应用').click()
      const combined = page.locator('.react-flow__node').filter({ hasText: operation })
      for (const port of ['left', 'right']) await expect(combined.locator(`[data-handleid="${port}"]`)).toHaveCount(1)
      if (operation === '查维') {
        await expect(library.getByRole('button', { name: '输出', exact: true })).toBeDisabled()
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
