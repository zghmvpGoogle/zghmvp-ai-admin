import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { buildEChartsTheme, readChartThemeTokens } from '@/components/charts/chart-theme'
import { initChart } from '@/components/charts/echarts-runtime'

describe('echarts-runtime 按需注册集成校验', () => {
  beforeEach(() => {
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
  })

  afterEach(() => {
    vi.restoreAllMocks()
    document.body.innerHTML = ''
    document.documentElement.removeAttribute('style')
  })

  it('按需加载的饼图将分组图例绘制到 SVG', () => {
    const container = document.createElement('div')
    document.body.appendChild(container)
    const chart = initChart(container, {}, { renderer: 'svg', width: 400, height: 240 })
    try {
      chart.setOption({
        animation: false,
        legend: { data: ['技术部', '运营部'] },
        series: [
          {
            type: 'pie',
            name: '人数',
            label: { show: false },
            data: [
              { name: '技术部', value: 7 },
              { name: '运营部', value: 8 },
            ],
          },
        ],
      })
      expect(container.querySelector('svg')?.textContent).toContain('技术部')
      expect(container.querySelector('svg')?.textContent).toContain('运营部')
    } finally {
      chart.dispose()
    }
  })

  it('使用真实 ECharts 6 按需运行时与 SVGRenderer 渲染柱状/折线图并支持 setTheme 切换', () => {
    const root = document.documentElement
    root.style.setProperty('--chart-1', 'oklch(0.5218 0.2301 266.85)')
    root.style.setProperty('--foreground', 'oklch(0.18 0 0)')
    root.style.setProperty('--muted', 'oklch(0.47 0 0)')
    root.style.setProperty('--surface', 'oklch(1 0 0)')
    root.style.setProperty('--overlay', 'oklch(1 0 0)')
    root.style.setProperty('--separator', 'oklch(0.9551 0 0)')
    root.style.setProperty('--border', 'oklch(0.64 0 0)')

    const container = document.createElement('div')
    document.body.appendChild(container)

    const lightTheme = buildEChartsTheme(readChartThemeTokens(root))
    const chart = initChart(container, lightTheme, {
      renderer: 'svg',
      width: 400,
      height: 240,
    })

    chart.setOption({
      xAxis: { type: 'category', data: ['技术部', '产品部', '运营部'] },
      yAxis: { type: 'value' },
      tooltip: { trigger: 'axis' },
      series: [{ type: 'bar', name: '平均分', data: [88, 84, 91] }],
    })

    const svg = container.querySelector('svg')
    expect(svg).not.toBeNull()

    root.style.setProperty('--chart-1', 'oklch(0.6282 0.1852 267.96)')
    root.style.setProperty('--foreground', 'oklch(0.93 0 0)')
    const darkTheme = buildEChartsTheme(readChartThemeTokens(root))
    expect(() => {
      chart.setTheme(darkTheme)
    }).not.toThrow()

    chart.dispose()
    expect(chart.isDisposed()).toBe(true)
  })
})
