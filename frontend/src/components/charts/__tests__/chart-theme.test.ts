import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  buildEChartsTheme,
  observeDocumentThemeChange,
  oklchToRgbString,
  readChartThemeTokens,
} from '@/components/charts/chart-theme'

describe('chart-theme 令牌解析与亮暗主题同步', () => {
  afterEach(() => {
    document.documentElement.removeAttribute('data-theme')
    document.documentElement.removeAttribute('style')
  })

  it('能将 OKLCH 颜色（含透明度与百分比亮度）转换为 ZRender 可解析的 rgb/rgba 字符串', () => {
    // 极客蓝主色 #2F54EB ≈ rgb(47, 84, 235)
    expect(oklchToRgbString('oklch(0.5218 0.2301 266.85)')).toMatch(/^rgb\(\d+, \d+, \d+\)$/)
    expect(oklchToRgbString('oklch(1 0 0)')).toBe('rgb(255, 255, 255)')
    expect(oklchToRgbString('oklch(0 0 0)')).toBe('rgb(0, 0, 0)')
    expect(oklchToRgbString('oklch(50% 0 0 / 0.5)')).toBe('rgba(99, 99, 99, 0.5)')
    expect(oklchToRgbString('oklch(0 0 0 / 45%)')).toBe('rgba(0, 0, 0, 0.45)')
    // 非 OKLCH 色值原样透传
    expect(oklchToRgbString('#2F54EB')).toBe('#2F54EB')
    expect(oklchToRgbString('rgb(10, 20, 30)')).toBe('rgb(10, 20, 30)')
  })

  it('从根节点计算样式读取图表色板与语义令牌并展开 var() 引用', () => {
    const root = document.documentElement
    root.style.setProperty('--chart-1', 'oklch(0.5218 0.2301 266.85)')
    root.style.setProperty('--chart-2', 'oklch(0.7381 0.1238 194.8)')
    root.style.setProperty('--chart-3', 'oklch(0.7256 0.2182 138.49)')
    root.style.setProperty('--chart-4', 'oklch(0.8016 0.1651 76)')
    root.style.setProperty('--chart-5', 'oklch(0.4942 0.2284 295.58)')
    root.style.setProperty('--chart-6', 'oklch(0.6338 0.2345 353.15)')
    root.style.setProperty('--chart-7', 'oklch(0.6676 0.2112 36.9)')
    root.style.setProperty('--chart-8', 'oklch(0.5987 0.2194 259.04)')
    root.style.setProperty('--foreground', 'oklch(0.18 0 0)')
    root.style.setProperty('--muted', 'oklch(0.47 0 0)')
    root.style.setProperty('--surface', 'oklch(1 0 0)')
    root.style.setProperty('--overlay', 'oklch(1 0 0)')
    root.style.setProperty('--separator', 'oklch(0.9551 0 0)')
    root.style.setProperty('--border', 'oklch(0.64 0 0)')
    root.style.setProperty('--chart-grid', 'var(--separator)')
    root.style.setProperty('--chart-axis', 'var(--border)')
    root.style.setProperty('--success', 'oklch(0.7256 0.2182 138.49)')
    root.style.setProperty('--warning', 'oklch(0.8016 0.1651 76)')
    root.style.setProperty('--danger', 'oklch(0.56 0.215 25.5)')

    const tokens = readChartThemeTokens(root)
    expect(tokens.palette).toHaveLength(8)
    expect(tokens.palette[0]).toMatch(/^rgb\(4[6-8], 8[3-5], 23[4-6]\)$/)
    expect(tokens.surface).toBe('rgb(255, 255, 255)')
    expect(tokens.chartGrid).toBe('rgb(240, 240, 240)')
    expect(tokens.chartAxis).toBe('rgb(140, 140, 140)')

    const theme = buildEChartsTheme(tokens)
    expect(theme.color).toEqual(tokens.palette)
    expect(theme.backgroundColor).toBe('transparent')
    expect(theme.textStyle).toMatchObject({ color: tokens.foreground })
    expect(theme.tooltip).toMatchObject({
      backgroundColor: tokens.overlay,
      borderColor: tokens.separator,
    })
  })

  it('监听 html[data-theme] 变更并在取消订阅后停止回调', async () => {
    const onChange = vi.fn()
    const unsubscribe = observeDocumentThemeChange(onChange)

    document.documentElement.setAttribute('data-theme', 'brand-dark')
    await Promise.resolve()
    expect(onChange).toHaveBeenCalledTimes(1)

    unsubscribe()
    document.documentElement.setAttribute('data-theme', 'brand-light')
    await Promise.resolve()
    expect(onChange).toHaveBeenCalledTimes(1)
  })
})
