/// <reference lib="dom" />
import { expect, test, type Page } from '@playwright/test'

const HARNESS_URL = '/e2e/brand-theme-harness.html'

interface RadiusCorners {
  topLeft: string
  topRight: string
  bottomRight: string
  bottomLeft: string
}

interface ShadowLayer {
  color: string
  offsetX: number
  offsetY: number
  blur: number
  spread: number
  inset: boolean
}

function splitShadowLayers(boxShadow: string): string[] {
  if (!boxShadow || boxShadow === 'none') return []
  const layers: string[] = []
  let depth = 0
  let start = 0
  for (let i = 0; i < boxShadow.length; i += 1) {
    const ch = boxShadow[i]
    if (ch === '(') depth += 1
    else if (ch === ')') depth -= 1
    else if (ch === ',' && depth === 0) {
      layers.push(boxShadow.slice(start, i).trim())
      start = i + 1
    }
  }
  const tail = boxShadow.slice(start).trim()
  if (tail) layers.push(tail)
  return layers
}

function parseShadowLayers(boxShadow: string): ShadowLayer[] {
  const result: ShadowLayer[] = []
  for (const raw of splitShadowLayers(boxShadow)) {
    const inset = /\binset\b/.test(raw)
    const withoutInset = raw.replace(/\binset\b/g, '').trim()
    const match =
      /^(.*?\)|#[0-9a-fA-F]+|[a-zA-Z]+)\s+(-?\d+(?:\.\d+)?)px\s+(-?\d+(?:\.\d+)?)px\s+(-?\d+(?:\.\d+)?)px(?:\s+(-?\d+(?:\.\d+)?)px)?$/.exec(
        withoutInset,
      )
    if (!match) continue
    const [, color, offsetX, offsetY, blur, spread] = match
    if (!color || !offsetX || !offsetY || !blur) continue
    result.push({
      color: color.trim(),
      offsetX: Number.parseFloat(offsetX),
      offsetY: Number.parseFloat(offsetY),
      blur: Number.parseFloat(blur),
      spread: spread ? Number.parseFloat(spread) : 0,
      inset,
    })
  }
  return result
}

function findFocusRingLayer(boxShadow: string, focusColor: string): ShadowLayer | undefined {
  return parseShadowLayers(boxShadow).find(
    (layer) =>
      !layer.inset &&
      layer.color === focusColor &&
      layer.offsetX === 0 &&
      layer.offsetY === 0 &&
      layer.blur === 0 &&
      layer.spread >= 2,
  )
}

async function resolveComputedColor(page: Page, cssValue: string): Promise<string> {
  return page.evaluate((value) => {
    const probe = document.createElement('span')
    probe.style.color = value
    document.body.append(probe)
    const computed = getComputedStyle(probe).color
    probe.remove()
    return computed
  }, cssValue)
}

async function readCorners(page: Page, testId: string): Promise<RadiusCorners> {
  return page.evaluate((id) => {
    const el = document.querySelector(`[data-testid="${id}"]`)
    if (!el) throw new Error(`未找到测试节点: ${id}`)
    const style = getComputedStyle(el)
    return {
      topLeft: style.borderTopLeftRadius,
      topRight: style.borderTopRightRadius,
      bottomRight: style.borderBottomRightRadius,
      bottomLeft: style.borderBottomLeftRadius,
    }
  }, testId)
}

async function tabToElement(page: Page, testId: string, maxTabs = 40): Promise<void> {
  for (let i = 0; i < maxTabs; i += 1) {
    await page.keyboard.press('Tab')
    const matched = await page.evaluate((id) => document.activeElement?.getAttribute('data-testid') === id, testId)
    if (matched) return
  }
  throw new Error(`键盘 Tab 未能在 ${String(maxTabs)} 次内聚焦至 ${testId}`)
}

test.describe('极客蓝混合品牌主题运行时计算样式与交互回归', () => {
  test('独立夹具在 brand-light 与 brand-dark 下令牌、对比色、微圆角、表格状态、焦点环与 Portal 弹层全部生效', async ({
    page,
  }) => {
    const consoleErrors: string[] = []
    const pageErrors: string[] = []

    // 关闭过渡动画以即时读取稳态计算样式
    await page.emulateMedia({ reducedMotion: 'reduce' })

    page.on('console', (msg) => {
      if (msg.type() === 'error') {
        consoleErrors.push(msg.text())
      }
    })
    page.on('pageerror', (err) => {
      pageErrors.push(err.message)
    })

    await page.goto(HARNESS_URL)
    await expect(page.getByTestId('brand-surface-card')).toBeVisible()
    await expect(page.getByTestId('brand-field-error')).toBeVisible()

    const readSnapshot = () =>
      page.evaluate(() => {
        const root = document.documentElement
        const rootStyle = getComputedStyle(root)
        const bodyStyle = getComputedStyle(document.body)

        const styleOf = (testId: string) => {
          const el = document.querySelector(`[data-testid="${testId}"]`)
          if (!el) throw new Error(`缺少测试元素: ${testId}`)
          return getComputedStyle(el)
        }

        const card = styleOf('brand-surface-card')
        const primaryBtn = styleOf('brand-primary-button')
        const outlineBtn = styleOf('brand-outline-button')
        const dangerBtn = styleOf('brand-danger-button')
        const chip = styleOf('brand-status-chip')
        const dangerSolidChip = styleOf('brand-danger-solid-chip')
        const input = styleOf('brand-field-input')
        const invalidLabel = styleOf('brand-invalid-label')
        const fieldError = styleOf('brand-field-error')

        return {
          theme: root.getAttribute('data-theme'),
          colorScheme: rootStyle.colorScheme,
          backgroundVar: rootStyle.getPropertyValue('--background').trim(),
          surfaceVar: rootStyle.getPropertyValue('--surface').trim(),
          accentVar: rootStyle.getPropertyValue('--accent').trim(),
          dangerVar: rootStyle.getPropertyValue('--danger').trim(),
          borderVar: rootStyle.getPropertyValue('--border').trim(),
          fieldBorderVar: rootStyle.getPropertyValue('--field-border').trim(),
          radiusVar: rootStyle.getPropertyValue('--radius').trim(),
          fieldRadiusVar: rootStyle.getPropertyValue('--field-radius').trim(),
          fieldBorderWidthVar: rootStyle.getPropertyValue('--field-border-width').trim(),
          surfaceShadowVar: rootStyle.getPropertyValue('--surface-shadow').trim(),
          bodyBg: bodyStyle.backgroundColor,
          bodyColor: bodyStyle.color,
          cardBg: card.backgroundColor,
          cardRadius: card.borderRadius,
          primaryBtnBg: primaryBtn.backgroundColor,
          primaryBtnRadius: primaryBtn.borderRadius,
          primaryBtnHeight: primaryBtn.height,
          outlineBtnBg: outlineBtn.backgroundColor,
          outlineBtnRadius: outlineBtn.borderRadius,
          outlineBtnBorderColor: outlineBtn.borderTopColor,
          dangerBtnBg: dangerBtn.backgroundColor,
          dangerBtnColor: dangerBtn.color,
          chipBg: chip.backgroundColor,
          chipColor: chip.color,
          chipRadius: chip.borderRadius,
          dangerSolidChipBg: dangerSolidChip.backgroundColor,
          dangerSolidChipColor: dangerSolidChip.color,
          dangerSolidChipRadius: dangerSolidChip.borderRadius,
          inputBg: input.backgroundColor,
          inputRadius: input.borderRadius,
          inputHeight: input.height,
          inputBorderWidth: input.borderTopWidth,
          inputBorderColor: input.borderTopColor,
          invalidLabelColor: invalidLabel.color,
          fieldErrorColor: fieldError.color,
          fieldErrorOpacity: fieldError.opacity,
        }
      })

    // 1. brand-light 基准、danger AA 与静止描边校验
    const light = await readSnapshot()
    expect(light.theme).toBe('brand-light')
    expect(light.colorScheme).toBe('light')
    expect(light.backgroundVar).toMatch(/oklch\((1|100%)\s+0\s+0\)/)
    expect(light.surfaceVar).toMatch(/oklch\((1|100%)\s+0\s+0\)/)
    expect(light.accentVar).toMatch(/oklch\((0\.5218|52\.18%)\s+0?\.2301\s+266\.85\)/)
    expect(light.radiusVar).toMatch(/^0?\.5rem$/)
    expect(light.fieldRadiusVar).toMatch(/^0?\.375rem$/)
    expect(light.fieldBorderWidthVar).toBe('1px')
    expect(light.bodyBg).toBe('oklch(1 0 0)')
    expect(light.cardBg).toBe('oklch(1 0 0)')
    expect(light.cardRadius).toBe('8px')
    expect(light.primaryBtnBg).toBe('oklch(0.5218 0.2301 266.85)')
    expect(light.primaryBtnRadius).toBe('6px')
    expect(light.primaryBtnHeight).toBe('32px')
    expect(light.outlineBtnBg).toBe('oklch(1 0 0)')
    expect(light.outlineBtnRadius).toBe('6px')
    expect(light.outlineBtnBorderColor).toBe('oklch(0.64 0 0)')
    expect(light.dangerBtnBg).toBe('oklch(0.56 0.215 25.5)')
    expect(light.dangerBtnColor).toBe('oklch(0.9911 0 0)')
    expect(light.chipBg).toBe('oklch(0.9693 0.0144 264.5)')
    expect(light.chipRadius).toBe('4px')
    expect(light.dangerSolidChipBg).toBe('oklch(0.56 0.215 25.5)')
    expect(light.dangerSolidChipColor).toBe('oklch(0.9911 0 0)')
    expect(light.dangerSolidChipRadius).toBe('4px')
    expect(light.inputBg).toBe('oklch(1 0 0)')
    expect(light.inputRadius).toBe('6px')
    expect(light.inputHeight).toBe('32px')
    expect(light.inputBorderWidth).toBe('1px')
    expect(light.inputBorderColor).toBe('oklch(0.64 0 0)')
    expect(light.invalidLabelColor).toBe('oklch(0.56 0.215 25.5)')
    expect(light.fieldErrorColor).toBe('oklch(0.56 0.215 25.5)')
    expect(light.fieldErrorOpacity).toBe('1')

    // 2. ButtonGroup & ToggleButtonGroup 微圆角与内接角 0px 校验
    expect(await readCorners(page, 'brand-bg-h-first')).toEqual({
      topLeft: '6px',
      topRight: '0px',
      bottomRight: '0px',
      bottomLeft: '6px',
    })
    expect(await readCorners(page, 'brand-bg-h-middle')).toEqual({
      topLeft: '0px',
      topRight: '0px',
      bottomRight: '0px',
      bottomLeft: '0px',
    })
    expect(await readCorners(page, 'brand-bg-h-last')).toEqual({
      topLeft: '0px',
      topRight: '6px',
      bottomRight: '6px',
      bottomLeft: '0px',
    })
    expect(await readCorners(page, 'brand-bg-sm-first')).toEqual({
      topLeft: '4px',
      topRight: '0px',
      bottomRight: '0px',
      bottomLeft: '4px',
    })
    expect(await readCorners(page, 'brand-bg-sm-last')).toEqual({
      topLeft: '0px',
      topRight: '4px',
      bottomRight: '4px',
      bottomLeft: '0px',
    })
    expect(await readCorners(page, 'brand-bg-lg-first')).toEqual({
      topLeft: '6px',
      topRight: '0px',
      bottomRight: '0px',
      bottomLeft: '6px',
    })
    expect(await readCorners(page, 'brand-bg-lg-middle')).toEqual({
      topLeft: '0px',
      topRight: '0px',
      bottomRight: '0px',
      bottomLeft: '0px',
    })
    expect(await readCorners(page, 'brand-bg-lg-last')).toEqual({
      topLeft: '0px',
      topRight: '6px',
      bottomRight: '6px',
      bottomLeft: '0px',
    })
    expect(await readCorners(page, 'brand-bg-v-first')).toEqual({
      topLeft: '6px',
      topRight: '6px',
      bottomRight: '0px',
      bottomLeft: '0px',
    })
    expect(await readCorners(page, 'brand-bg-v-last')).toEqual({
      topLeft: '0px',
      topRight: '0px',
      bottomRight: '6px',
      bottomLeft: '6px',
    })
    expect(await readCorners(page, 'brand-bg-single')).toEqual({
      topLeft: '6px',
      topRight: '6px',
      bottomRight: '6px',
      bottomLeft: '6px',
    })
    expect(await readCorners(page, 'brand-tbg-first')).toEqual({
      topLeft: '6px',
      topRight: '0px',
      bottomRight: '0px',
      bottomLeft: '6px',
    })
    expect(await readCorners(page, 'brand-tbg-middle')).toEqual({
      topLeft: '0px',
      topRight: '0px',
      bottomRight: '0px',
      bottomLeft: '0px',
    })
    expect(await readCorners(page, 'brand-tbg-last')).toEqual({
      topLeft: '0px',
      topRight: '6px',
      bottomRight: '6px',
      bottomLeft: '0px',
    })
    expect(await readCorners(page, 'brand-tbg-sm-first')).toEqual({
      topLeft: '4px',
      topRight: '0px',
      bottomRight: '0px',
      bottomLeft: '4px',
    })
    expect(await readCorners(page, 'brand-tbg-lg-first')).toEqual({
      topLeft: '6px',
      topRight: '0px',
      bottomRight: '0px',
      bottomLeft: '6px',
    })
    expect(await readCorners(page, 'brand-tbg-lg-last')).toEqual({
      topLeft: '0px',
      topRight: '6px',
      bottomRight: '6px',
      bottomLeft: '0px',
    })
    expect(await readCorners(page, 'brand-tbg-detached-first')).toEqual({
      topLeft: '6px',
      topRight: '6px',
      bottomRight: '6px',
      bottomLeft: '6px',
    })

    // 3. Table selected 行在 hover 时保持选中底色，普通行 hover 展示次级底色
    const selectedRow = page.getByTestId('brand-table-row-1')
    const selectedCell = page.getByTestId('brand-table-row-1-cell')
    const normalRow = page.getByTestId('brand-table-row-2')
    const normalCell = page.getByTestId('brand-table-row-2-cell')

    await expect(selectedRow).toHaveAttribute('data-selected', 'true')
    const lightSelectedBg = await selectedCell.evaluate((el) => getComputedStyle(el).backgroundColor)
    expect(lightSelectedBg).toBe('oklch(0.9693 0.0144 264.5)')

    await selectedCell.hover()
    const lightSelectedHoverBg = await selectedCell.evaluate((el) => getComputedStyle(el).backgroundColor)
    expect(lightSelectedHoverBg).toBe(lightSelectedBg)

    await normalCell.hover()
    await expect(normalRow).not.toHaveAttribute('data-selected', 'true')
    const lightNormalHoverBg = await normalCell.evaluate((el) => getComputedStyle(el).backgroundColor)
    expect(lightNormalHoverBg).toBe('oklch(0.9851 0 0)')

    // 4. 键盘 Tab 聚焦焦点环校验（对比聚焦前后差异，精确验证 2px spread + 计算后 --focus 色）
    const lightFocusColor = await resolveComputedColor(page, 'var(--focus)')
    const lightRingOffsetColor = await resolveComputedColor(page, 'var(--background)')
    const primaryBeforeFocus = await page
      .getByTestId('brand-primary-button')
      .evaluate((el) => getComputedStyle(el).boxShadow)
    const inputBeforeFocus = await page
      .getByTestId('brand-field-input')
      .evaluate((el) => getComputedStyle(el).boxShadow)

    // 聚焦前不应匹配任何焦点环（避免把主按钮常驻 0 2px 0 装饰阴影或输入框 0 0 0 0 transparent 误判为焦点环）
    expect(findFocusRingLayer(primaryBeforeFocus, lightFocusColor)).toBeUndefined()
    expect(findFocusRingLayer(inputBeforeFocus, lightFocusColor)).toBeUndefined()

    await tabToElement(page, 'brand-primary-button')
    const primaryFocusStyle = await page.getByTestId('brand-primary-button').evaluate((el) => {
      const style = getComputedStyle(el)
      return {
        boxShadow: style.boxShadow,
        dataFocusVisible: el.getAttribute('data-focus-visible'),
      }
    })
    expect(primaryFocusStyle.dataFocusVisible).toBe('true')
    expect(primaryFocusStyle.boxShadow).not.toBe(primaryBeforeFocus)
    const primaryFocusLayers = parseShadowLayers(primaryFocusStyle.boxShadow)
    const primaryRingIndex = primaryFocusLayers.findIndex(
      (layer) =>
        !layer.inset &&
        layer.color === lightFocusColor &&
        layer.offsetX === 0 &&
        layer.offsetY === 0 &&
        layer.blur === 0 &&
        layer.spread === 4,
    )
    const primaryOffsetIndex = primaryFocusLayers.findIndex(
      (layer) =>
        !layer.inset &&
        layer.color === lightRingOffsetColor &&
        layer.offsetX === 0 &&
        layer.offsetY === 0 &&
        layer.blur === 0 &&
        layer.spread === 2,
    )
    expect(
      primaryRingIndex,
      `主按钮缺少 4px 外层 --focus 焦点环: ${primaryFocusStyle.boxShadow} (expected ${lightFocusColor})`,
    ).toBeGreaterThanOrEqual(0)
    expect(
      primaryOffsetIndex,
      `主按钮缺少 2px 背景色间隔层: ${primaryFocusStyle.boxShadow} (expected ${lightRingOffsetColor})`,
    ).toBeGreaterThanOrEqual(0)
    expect(
      primaryOffsetIndex,
      `2px 背景色间隔层必须位于 4px --focus 层之前以形成 2px 可见焦点环: ${primaryFocusStyle.boxShadow}`,
    ).toBeLessThan(primaryRingIndex)

    await tabToElement(page, 'brand-field-input')
    const inputFocusStyle = await page.getByTestId('brand-field-input').evaluate((el) => {
      const style = getComputedStyle(el)
      return {
        boxShadow: style.boxShadow,
        borderColor: style.borderTopColor,
      }
    })
    expect(inputFocusStyle.boxShadow).not.toBe(inputBeforeFocus)
    const inputRingLayer = findFocusRingLayer(inputFocusStyle.boxShadow, lightFocusColor)
    expect(
      inputRingLayer,
      `输入框缺少真实 2px --focus 焦点环: ${inputFocusStyle.boxShadow} (expected ${lightFocusColor})`,
    ).toBeDefined()
    expect(inputRingLayer?.spread).toBe(2)
    expect(inputFocusStyle.borderColor).toBe(lightFocusColor)

    // 5. 真实 Portal 弹层在 brand-light 下挂载于 document.body 且样式正确
    await page.getByTestId('brand-popover-trigger').click()
    const popoverContent = page.getByTestId('brand-popover-content')
    await expect(popoverContent).toBeVisible()

    const readPopoverStyle = () =>
      popoverContent.evaluate((el) => {
        const style = getComputedStyle(el)
        return {
          inAppRoot: el.closest('#root') !== null,
          inBody: document.body.contains(el),
          bg: style.backgroundColor,
          color: style.color,
          radius: style.borderRadius,
        }
      })

    const lightPopover = await readPopoverStyle()
    expect(lightPopover.inBody).toBe(true)
    expect(lightPopover.inAppRoot).toBe(false)
    expect(lightPopover.bg).toBe('oklch(1 0 0)')
    expect(lightPopover.color).toBe('oklch(0.18 0 0)')
    expect(lightPopover.radius).toBe('8px')

    // 6. 切换至 brand-dark 并校验主体控件、表格状态与已挂载 Portal 弹层同步生效
    await page.evaluate(() => {
      document.documentElement.setAttribute('data-theme', 'brand-dark')
    })

    const darkPopover = await readPopoverStyle()
    expect(darkPopover.inBody).toBe(true)
    expect(darkPopover.inAppRoot).toBe(false)
    expect(darkPopover.bg).toBe('oklch(0.2393 0 0)')
    expect(darkPopover.color).toBe('oklch(0.93 0 0)')
    expect(darkPopover.radius).toBe('8px')

    await page.keyboard.press('Escape')
    await expect(popoverContent).not.toBeVisible()

    const dark = await readSnapshot()
    expect(dark.theme).toBe('brand-dark')
    expect(dark.colorScheme).toBe('dark')
    expect(dark.backgroundVar).toMatch(/oklch\((0\.1448|14\.48%)\s+0\s+0\)/)
    expect(dark.surfaceVar).toMatch(/oklch\((0\.1913|19\.13%)\s+0\s+0\)/)
    expect(dark.accentVar).toMatch(/oklch\((0\.5423|54\.23%)\s+0?\.2118\s+267\.88\)/)
    expect(dark.radiusVar).toMatch(/^0?\.5rem$/)
    expect(dark.fieldRadiusVar).toMatch(/^0?\.375rem$/)
    expect(dark.surfaceShadowVar).toBe('0 0 0 0 transparent')
    expect(dark.bodyBg).toBe('oklch(0.1448 0 0)')
    expect(dark.cardBg).toBe('oklch(0.1913 0 0)')
    expect(dark.cardRadius).toBe('8px')
    expect(dark.primaryBtnBg).toBe('oklch(0.5423 0.2118 267.88)')
    expect(dark.primaryBtnRadius).toBe('6px')
    expect(dark.primaryBtnHeight).toBe('32px')
    expect(dark.outlineBtnBg).toBe('oklch(0.1913 0 0)')
    expect(dark.outlineBtnRadius).toBe('6px')
    expect(dark.outlineBtnBorderColor).toBe('oklch(0.53 0 0)')
    expect(dark.dangerBtnBg).toBe('oklch(0.5673 0.1905 24.17)')
    expect(dark.dangerBtnColor).toBe('oklch(0.9911 0 0)')
    expect(dark.chipBg).toBe('oklch(0.2077 0.038 275.77)')
    expect(dark.chipColor).toBe('oklch(0.7357 0.1357 268.13)')
    expect(dark.chipRadius).toBe('4px')
    expect(dark.dangerSolidChipBg).toBe('oklch(0.7 0.185 24)')
    expect(dark.dangerSolidChipColor).toBe('oklch(0.18 0 0)')
    expect(dark.dangerSolidChipRadius).toBe('4px')
    expect(dark.inputBg).toBe('oklch(0.1913 0 0)')
    expect(dark.inputRadius).toBe('6px')
    expect(dark.inputHeight).toBe('32px')
    expect(dark.inputBorderWidth).toBe('1px')
    expect(dark.inputBorderColor).toBe('oklch(0.53 0 0)')
    expect(dark.invalidLabelColor).toBe('oklch(0.7 0.185 24)')
    expect(dark.fieldErrorColor).toBe('oklch(0.7 0.185 24)')

    // 7. brand-dark 下再次验证 selected 行 hover 保持暗色选中底色
    await selectedCell.hover()
    const darkSelectedHoverBg = await selectedCell.evaluate((el) => getComputedStyle(el).backgroundColor)
    expect(darkSelectedHoverBg).toBe('oklch(0.2077 0.038 275.77)')

    expect(consoleErrors).toEqual([])
    expect(pageErrors).toEqual([])
  })

  test('ProSelect 防重叠、QueryFilter/分页器随密度统一高度与 InputGroup 内嵌单位在宽窄视口与亮暗模式下几何无重叠', async ({
    page,
  }) => {
    const consoleErrors: string[] = []
    const pageErrors: string[] = []

    await page.emulateMedia({ reducedMotion: 'reduce' })
    page.on('console', (msg) => {
      if (msg.type() === 'error') {
        consoleErrors.push(msg.text())
      }
    })
    page.on('pageerror', (err) => {
      pageErrors.push(err.message)
    })

    await page.goto(HARNESS_URL)
    await expect(page.getByTestId('brand-controls-audit-card')).toBeVisible()

    const viewports = [
      { name: '标准', width: 1280, height: 900, mode: 'standard', control: 32, small: 28 },
      { name: '紧凑', width: 1280, height: 900, mode: 'compact', control: 26, small: 24 },
      { name: '窄屏', width: 420, height: 900, mode: 'compact', control: 36, small: 32 },
    ] as const
    const themes = ['brand-light', 'brand-dark'] as const

    for (const vp of viewports) {
      await page.setViewportSize({ width: vp.width, height: vp.height })
      await page.evaluate((mode) => {
        document.documentElement.dataset.uiDensity = mode
      }, vp.mode)
      for (const theme of themes) {
        await page.evaluate((nextTheme) => {
          document.documentElement.setAttribute('data-theme', nextTheme)
        }, theme)

        const metrics = await page.evaluate(() => {
          const must = (selector: string) => {
            const el = document.querySelector<HTMLElement>(selector)
            if (!el) throw new Error(`未找到节点: ${selector}`)
            return el
          }
          const rectOf = (el: HTMLElement) => {
            const r = el.getBoundingClientRect()
            return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height }
          }

          const inspectSelect = (testId: string) => {
            const trigger = must(`[data-testid="${testId}"]`)
            const value = trigger.querySelector<HTMLElement>('[data-slot="select-value"]')
            const clearBtn = trigger.querySelector<HTMLElement>('[data-slot="select-clear-button"]')
            const indicator = trigger.querySelector<HTMLElement>('[data-slot="select-default-indicator"]')
            if (!value || !clearBtn || !indicator) {
              throw new Error(`ProSelect ${testId} 缺少内部插槽`)
            }
            const innerSpan = value.querySelector<HTMLElement>('span') ?? value
            return {
              trigger: rectOf(trigger),
              value: rectOf(value),
              clear: rectOf(clearBtn),
              indicator: rectOf(indicator),
              isTruncated: innerSpan.scrollWidth > innerSpan.clientWidth,
              text: trigger.textContent,
            }
          }

          const unitGroup = must('[data-testid="audit-unit-group"]')
          const unitInput = must('[data-testid="audit-unit-input"]')
          const unitSuffix = must('[data-testid="audit-unit-suffix"]')

          const searchGroup = must('[data-testid="audit-search-group"]')
          const searchPrefix = must('[data-testid="audit-search-prefix"]')
          const searchInput = must('[data-testid="audit-search-input"]')

          const filterCard = must('[data-testid="audit-query-filter"]')
          const filterButtons = Array.from(filterCard.querySelectorAll<HTMLElement>('button')).filter(
            (btn) => btn.getAttribute('data-testid') !== 'audit-filter-select',
          )
          const pageSizeSelect = must('[data-testid="audit-page-size-select"]')
          const page1 = must('[data-testid="audit-page-1"]')
          const page2 = must('[data-testid="audit-page-2"]')
          const inspectRadioGroup = (testId: string) => {
            const group = must(`[data-testid="${testId}"]`)
            const radios = Array.from(group.querySelectorAll<HTMLElement>('[data-slot="radio"]'))
            return radios.map((radio) => {
              const content = radio.querySelector<HTMLElement>(':scope > [data-slot="radio-content"]')
              const control = content?.querySelector<HTMLElement>('[data-slot="radio-control"]')
              const label = content?.querySelector<HTMLElement>('[data-slot="label"]')
              const desc = radio.querySelector<HTMLElement>(':scope > [data-slot="description"]')
              if (!content || !control || !label) {
                throw new Error(`ProRadioGroup ${testId} 缺少必要插槽`)
              }
              const descRect = desc ? rectOf(desc) : null
              const descPaddingLeft = desc ? Number.parseFloat(getComputedStyle(desc).paddingLeft) : 0
              return {
                control: rectOf(control),
                content: rectOf(content),
                label: rectOf(label),
                desc: descRect ? { ...descRect, contentLeft: descRect.left + descPaddingLeft } : null,
              }
            })
          }

          return {
            hasHorizontalOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
            selectMd: inspectSelect('audit-select-md'),
            selectSm: inspectSelect('audit-select-sm'),
            unit: {
              group: rectOf(unitGroup),
              input: rectOf(unitInput),
              suffix: rectOf(unitSuffix),
            },
            search: {
              group: rectOf(searchGroup),
              prefix: rectOf(searchPrefix),
              input: rectOf(searchInput),
            },
            heights: {
              filterInput: rectOf(must('[data-testid="audit-filter-input"]')).height,
              filterSelect: rectOf(must('[data-testid="audit-filter-select"]')).height,
              filterButtons: filterButtons.map((btn) => rectOf(btn).height),
              pageSizeSelect: rectOf(pageSizeSelect).height,
              pagePrev: rectOf(must('[data-testid="audit-page-prev"]')).height,
              page1: rectOf(page1).height,
              page2: rectOf(page2).height,
              pageNext: rectOf(must('[data-testid="audit-page-next"]')).height,
            },
            paginationBorders: {
              pageSizeBorder: getComputedStyle(pageSizeSelect).borderTopColor,
              page1Border: getComputedStyle(page1).borderTopColor,
              page2Border: getComputedStyle(page2).borderTopColor,
            },
            radioHorizontal: inspectRadioGroup('audit-radio-horizontal'),
            radioVertical: inspectRadioGroup('audit-radio-vertical'),
          }
        })

        const ctx = `${vp.name}/${theme}`
        expect(metrics.hasHorizontalOverflow, `${ctx} 不得出现页面横向溢出`).toBe(false)

        // 1. ProSelect md & sm：文字、清除按钮、右侧箭头严格不重叠且单行截断
        expect(Math.round(metrics.selectMd.trigger.height), `${ctx} md select 高度`).toBe(vp.control)
        expect(metrics.selectMd.isTruncated, `${ctx} md select 应单行截断`).toBe(true)
        expect(metrics.selectMd.text, `${ctx} md select 不得泄漏 meta`).not.toContain('tenant:audit:read')
        expect(metrics.selectMd.value.right, `${ctx} md value 不得重叠 clear`).toBeLessThanOrEqual(
          metrics.selectMd.clear.left + 0.5,
        )
        expect(metrics.selectMd.clear.right, `${ctx} md clear 不得重叠 indicator`).toBeLessThanOrEqual(
          metrics.selectMd.indicator.left + 0.5,
        )
        expect(metrics.selectMd.indicator.right, `${ctx} md indicator 不得溢出触发器`).toBeLessThanOrEqual(
          metrics.selectMd.trigger.right + 0.5,
        )

        expect(Math.round(metrics.selectSm.trigger.height), `${ctx} sm select 高度`).toBe(vp.small)
        expect(metrics.selectSm.isTruncated, `${ctx} sm select 应单行截断`).toBe(true)
        expect(metrics.selectSm.text, `${ctx} sm select 不得泄漏 description`).not.toContain('附加描述')
        expect(metrics.selectSm.value.right, `${ctx} sm value 不得重叠 clear`).toBeLessThanOrEqual(
          metrics.selectSm.clear.left + 0.5,
        )
        expect(metrics.selectSm.clear.right, `${ctx} sm clear 不得重叠 indicator`).toBeLessThanOrEqual(
          metrics.selectSm.indicator.left + 0.5,
        )

        // 2. InputGroup 内嵌单位后缀与前置图标：输入区自动收缩，绝不与单位/图标重叠
        expect(Math.round(metrics.unit.group.height), `${ctx} unit InputGroup 高度`).toBe(vp.control)
        expect(metrics.unit.input.right, `${ctx} unit input 不得重叠 suffix`).toBeLessThanOrEqual(
          metrics.unit.suffix.left + 0.5,
        )
        expect(metrics.unit.suffix.right, `${ctx} unit suffix 不得溢出容器`).toBeLessThanOrEqual(
          metrics.unit.group.right + 0.5,
        )
        expect(Math.round(metrics.search.group.height), `${ctx} search InputGroup 高度`).toBe(vp.control)
        expect(metrics.search.prefix.right, `${ctx} search prefix 不得重叠 input`).toBeLessThanOrEqual(
          metrics.search.input.left + 0.5,
        )

        // 3. QueryFilter 与分页器控件随界面密度统一
        expect(Math.round(metrics.heights.filterInput), `${ctx} filter input`).toBe(vp.control)
        expect(Math.round(metrics.heights.filterSelect), `${ctx} filter select`).toBe(vp.control)
        expect(metrics.heights.filterButtons.length).toBeGreaterThanOrEqual(2)
        for (const h of metrics.heights.filterButtons) {
          expect(Math.round(h), `${ctx} filter button`).toBe(vp.control)
        }
        expect(Math.round(metrics.heights.pageSizeSelect), `${ctx} page-size select`).toBe(vp.control)
        expect(Math.round(metrics.heights.pagePrev), `${ctx} pagination prev`).toBe(vp.control)
        expect(Math.round(metrics.heights.page1), `${ctx} pagination link 1`).toBe(vp.control)
        expect(Math.round(metrics.heights.page2), `${ctx} pagination link 2`).toBe(vp.control)
        expect(Math.round(metrics.heights.pageNext), `${ctx} pagination next`).toBe(vp.control)

        // 3b. 分页器非激活页码边框与左侧每页条数选择框同为 --border，当前激活页为 --accent
        const expectedBorder = await resolveComputedColor(page, 'var(--border)')
        const expectedAccent = await resolveComputedColor(page, 'var(--accent)')
        expect(metrics.paginationBorders.pageSizeBorder, `${ctx} 每页条数边框`).toBe(expectedBorder)
        expect(metrics.paginationBorders.page2Border, `${ctx} 非当前页码边框`).toBe(expectedBorder)
        expect(metrics.paginationBorders.page1Border, `${ctx} 当前激活页码边框`).toBe(expectedAccent)

        // 3c. ProRadioGroup 横向与带描述卡片模式均保持圆点位于标签左侧且与首行齐平，描述缩进与标签对齐
        expect(metrics.radioHorizontal.length).toBe(2)
        for (const item of metrics.radioHorizontal) {
          expect(item.control.right, `${ctx} 横向单选圆点应位于标签左侧`).toBeLessThanOrEqual(item.label.left + 0.5)
          expect(item.control.bottom, `${ctx} 横向单选圆点不得浮在标签正上方`).toBeGreaterThan(item.label.top + 4)
          expect(item.control.top, `${ctx} 横向单选圆点应与标签首行齐平`).toBeGreaterThanOrEqual(item.label.top - 2)
          expect(item.control.bottom, `${ctx} 横向单选圆点下缘应在首行高度内`).toBeLessThanOrEqual(item.label.top + 24)
        }
        expect(metrics.radioVertical.length).toBe(2)
        for (const item of metrics.radioVertical) {
          expect(item.control.right, `${ctx} 卡片单选圆点应位于标签左侧`).toBeLessThanOrEqual(item.label.left + 0.5)
          expect(item.control.bottom, `${ctx} 卡片单选圆点不得浮在标签正上方`).toBeGreaterThan(item.label.top + 4)
          expect(item.control.top, `${ctx} 卡片单选圆点应与标签首行齐平`).toBeGreaterThanOrEqual(item.label.top - 2)
          expect(item.control.bottom, `${ctx} 卡片单选圆点下缘应在首行高度内`).toBeLessThanOrEqual(item.label.top + 24)
          expect(item.desc, `${ctx} 卡片单选应包含描述`).not.toBeNull()
          if (item.desc) {
            expect(item.desc.top, `${ctx} 卡片单选描述应位于标签下方`).toBeGreaterThanOrEqual(item.label.bottom - 1)
            expect(
              Math.abs(item.desc.contentLeft - item.label.left),
              `${ctx} 卡片单选描述应与标签左对齐`,
            ).toBeLessThanOrEqual(2.5)
          }
        }
      }
    }

    // 4. 校验 InputGroup 聚焦态外焦点环完好（不被 overflow: hidden 裁切）
    await page.evaluate(() => {
      document.documentElement.setAttribute('data-theme', 'brand-light')
    })
    const focusColor = await resolveComputedColor(page, 'var(--focus)')
    await page.getByTestId('audit-unit-input').focus()
    const unitFocusShadow = await page.getByTestId('audit-unit-group').evaluate((el) => getComputedStyle(el).boxShadow)
    const unitFocusRing = findFocusRingLayer(unitFocusShadow, focusColor)
    expect(unitFocusRing, `InputGroup 聚焦缺少 2px --focus 焦点环: ${unitFocusShadow}`).toBeDefined()
    expect(unitFocusRing?.spread).toBe(2)

    expect(consoleErrors).toEqual([])
    expect(pageErrors).toEqual([])
  })
})
