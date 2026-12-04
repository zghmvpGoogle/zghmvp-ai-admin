/// <reference lib="dom" />
import { expect, test } from '@playwright/test'

test.describe('极客蓝混合品牌主题运行时计算样式校验', () => {
  test('brand-light 与 brand-dark 令牌与组件微圆角生效且控制台零报错', async ({ page }) => {
    const consoleErrors: string[] = []
    const pageErrors: string[] = []

    // 关闭过渡动画以即时读取切主题后的稳态计算样式
    await page.emulateMedia({ reducedMotion: 'reduce' })

    page.on('console', (msg) => {
      if (msg.type() === 'error') {
        consoleErrors.push(msg.text())
      }
    })
    page.on('pageerror', (err) => {
      pageErrors.push(err.message)
    })

    await page.goto('/')
    await expect(page.getByTestId('brand-surface-card')).toBeVisible()

    const readSnapshot = () =>
      page.evaluate(() => {
        const root = document.documentElement
        const rootStyle = getComputedStyle(root)
        const bodyStyle = getComputedStyle(document.body)
        const card = document.querySelector('[data-testid="brand-surface-card"]')
        const primaryBtn = document.querySelector('[data-testid="brand-primary-button"]')
        const outlineBtn = document.querySelector('[data-testid="brand-outline-button"]')
        const chip = document.querySelector('[data-testid="brand-status-chip"]')
        const input = document.querySelector('[data-testid="brand-field-input"]')

        return {
          theme: root.getAttribute('data-theme'),
          colorScheme: rootStyle.colorScheme,
          backgroundVar: rootStyle.getPropertyValue('--background').trim(),
          surfaceVar: rootStyle.getPropertyValue('--surface').trim(),
          accentVar: rootStyle.getPropertyValue('--accent').trim(),
          radiusVar: rootStyle.getPropertyValue('--radius').trim(),
          fieldRadiusVar: rootStyle.getPropertyValue('--field-radius').trim(),
          fieldBorderWidthVar: rootStyle.getPropertyValue('--field-border-width').trim(),
          surfaceShadowVar: rootStyle.getPropertyValue('--surface-shadow').trim(),
          bodyBg: bodyStyle.backgroundColor,
          bodyColor: bodyStyle.color,
          cardBg: card ? getComputedStyle(card).backgroundColor : '',
          cardRadius: card ? getComputedStyle(card).borderRadius : '',
          cardBorderColor: card ? getComputedStyle(card).borderTopColor : '',
          primaryBtnBg: primaryBtn ? getComputedStyle(primaryBtn).backgroundColor : '',
          primaryBtnRadius: primaryBtn ? getComputedStyle(primaryBtn).borderRadius : '',
          primaryBtnHeight: primaryBtn ? getComputedStyle(primaryBtn).height : '',
          outlineBtnBg: outlineBtn ? getComputedStyle(outlineBtn).backgroundColor : '',
          outlineBtnRadius: outlineBtn ? getComputedStyle(outlineBtn).borderRadius : '',
          chipBg: chip ? getComputedStyle(chip).backgroundColor : '',
          chipColor: chip ? getComputedStyle(chip).color : '',
          chipRadius: chip ? getComputedStyle(chip).borderRadius : '',
          inputBg: input ? getComputedStyle(input).backgroundColor : '',
          inputRadius: input ? getComputedStyle(input).borderRadius : '',
          inputHeight: input ? getComputedStyle(input).height : '',
          inputBorderWidth: input ? getComputedStyle(input).borderTopWidth : '',
        }
      })

    // 1. 默认 brand-light 校验
    const light = await readSnapshot()

    expect(light.theme).toBe('brand-light')
    expect(light.colorScheme).toBe('light')
    expect(light.backgroundVar).toMatch(/oklch\((0\.9702|97\.02%)\s+0\s+0\)/)
    expect(light.surfaceVar).toMatch(/oklch\((1|100%)\s+0\s+0\)/)
    expect(light.accentVar).toMatch(/oklch\((0\.5218|52\.18%)\s+0?\.2301\s+266\.85\)/)
    expect(light.radiusVar).toMatch(/^0?\.5rem$/)
    expect(light.fieldRadiusVar).toMatch(/^0?\.375rem$/)
    expect(light.fieldBorderWidthVar).toBe('1px')
    expect(light.bodyBg).toBe('oklch(0.9702 0 0)')
    expect(light.cardBg).toBe('oklch(1 0 0)')
    expect(light.cardRadius).toBe('8px')
    expect(light.primaryBtnBg).toBe('oklch(0.5218 0.2301 266.85)')
    expect(light.primaryBtnRadius).toBe('6px')
    expect(light.primaryBtnHeight).toBe('32px')
    expect(light.outlineBtnBg).toBe('oklch(1 0 0)')
    expect(light.outlineBtnRadius).toBe('6px')
    expect(light.chipBg).toBe('oklch(0.9693 0.0144 264.5)')
    expect(light.chipRadius).toBe('4px')
    expect(light.inputBg).toBe('oklch(1 0 0)')
    expect(light.inputRadius).toBe('6px')
    expect(light.inputHeight).toBe('32px')
    expect(light.inputBorderWidth).toBe('1px')

    // 2. 切换至 brand-dark 并校验全部令牌与组件计算样式同步生效
    await page.evaluate(() => {
      document.documentElement.setAttribute('data-theme', 'brand-dark')
    })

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
    expect(dark.chipBg).toBe('oklch(0.2077 0.038 275.77)')
    expect(dark.chipColor).toBe('oklch(0.7357 0.1357 268.13)')
    expect(dark.chipRadius).toBe('4px')
    expect(dark.inputBg).toBe('oklch(0.1913 0 0)')
    expect(dark.inputRadius).toBe('6px')
    expect(dark.inputHeight).toBe('32px')
    expect(dark.inputBorderWidth).toBe('1px')

    expect(consoleErrors).toEqual([])
    expect(pageErrors).toEqual([])
  })
})
