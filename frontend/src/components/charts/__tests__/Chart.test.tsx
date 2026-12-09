import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { Chart } from '@/components/charts/Chart'
import type { AppChartOption } from '@/components/charts/echarts-runtime'

const mockChartInstance = {
  setOption: vi.fn(),
  setTheme: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
  on: vi.fn(),
  off: vi.fn(),
  isDisposed: vi.fn(() => false),
}

const mockInitChart = vi.fn<(...args: unknown[]) => typeof mockChartInstance>(() => mockChartInstance)

vi.mock('@/components/charts/echarts-runtime', () => ({
  initChart: (...args: unknown[]) => mockInitChart(...args),
}))

const SAMPLE_OPTION: AppChartOption = {
  xAxis: { type: 'category', data: ['1月', '2月', '3月'] },
  yAxis: { type: 'value' },
  series: [{ type: 'line', data: [82, 85, 88] }],
}

function setThemeCssVars(mode: 'light' | 'dark'): void {
  const root = document.documentElement
  root.setAttribute('data-theme', mode === 'light' ? 'brand-light' : 'brand-dark')
  if (mode === 'light') {
    root.style.setProperty('--chart-1', 'oklch(0.5218 0.2301 266.85)')
    root.style.setProperty('--foreground', 'oklch(0.18 0 0)')
    root.style.setProperty('--muted', 'oklch(0.47 0 0)')
    root.style.setProperty('--surface', 'oklch(1 0 0)')
    root.style.setProperty('--overlay', 'oklch(1 0 0)')
    root.style.setProperty('--separator', 'oklch(0.9551 0 0)')
    root.style.setProperty('--border', 'oklch(0.64 0 0)')
    root.style.setProperty('--chart-grid', 'var(--separator)')
    root.style.setProperty('--chart-axis', 'var(--border)')
  } else {
    root.style.setProperty('--chart-1', 'oklch(0.6282 0.1852 267.96)')
    root.style.setProperty('--foreground', 'oklch(0.93 0 0)')
    root.style.setProperty('--muted', 'oklch(0.71 0 0)')
    root.style.setProperty('--surface', 'oklch(0.1913 0 0)')
    root.style.setProperty('--overlay', 'oklch(0.2393 0 0)')
    root.style.setProperty('--separator', 'oklch(0.2686 0 0)')
    root.style.setProperty('--border', 'oklch(0.53 0 0)')
    root.style.setProperty('--chart-grid', 'var(--separator)')
    root.style.setProperty('--chart-axis', 'var(--border)')
  }
}

describe('<Chart> 统一图表封装', () => {
  let resizeCallbacks: ResizeObserverCallback[] = []
  let originalResizeObserver: typeof ResizeObserver

  beforeEach(() => {
    vi.clearAllMocks()
    setThemeCssVars('light')
    resizeCallbacks = []
    originalResizeObserver = globalThis.ResizeObserver

    class MockResizeObserver implements ResizeObserver {
      private readonly cb: ResizeObserverCallback
      constructor(cb: ResizeObserverCallback) {
        this.cb = cb
        resizeCallbacks.push(cb)
      }
      observe(): void {}
      unobserve(): void {}
      disconnect(): void {
        resizeCallbacks = resizeCallbacks.filter((item) => item !== this.cb)
      }
    }
    globalThis.ResizeObserver = MockResizeObserver
  })

  afterEach(() => {
    globalThis.ResizeObserver = originalResizeObserver
    document.documentElement.removeAttribute('data-theme')
    document.documentElement.removeAttribute('style')
  })

  it('加载态展示骨架占位并暴露 status 语义，不初始化 ECharts 实例', () => {
    render(<Chart title="近 12 个月趋势" option={SAMPLE_OPTION} loading />)

    expect(screen.getByText('近 12 个月趋势')).toBeInTheDocument()
    expect(screen.getByRole('status', { name: '正在加载图表数据' })).toBeInTheDocument()
    expect(mockInitChart).not.toHaveBeenCalled()
  })

  it('空数据态（empty=true 或 option=null）展示统一中文空态与可选操作', () => {
    const { rerender } = render(
      <Chart
        title="得分分布"
        option={SAMPLE_OPTION}
        empty
        emptyTitle="本月暂无分布数据"
        emptyAction={<button type="button">切换月份</button>}
      />,
    )

    expect(screen.getByText('本月暂无分布数据')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '切换月份' })).toBeInTheDocument()
    expect(mockInitChart).not.toHaveBeenCalled()

    rerender(<Chart option={null} />)
    expect(screen.getByText('暂无图表数据')).toBeInTheDocument()
    expect(mockInitChart).not.toHaveBeenCalled()
  })

  it('错误态展示统一中文错误提示与重试按钮；重试进入 loading 时优先显示加载态', async () => {
    const user = userEvent.setup()
    const onRetry = vi.fn()

    const { rerender } = render(
      <Chart title="部门平均分对比" option={SAMPLE_OPTION} error="查询接口超时" onRetry={onRetry} />,
    )

    expect(screen.getByRole('alert')).toHaveTextContent('查询接口超时')
    await user.click(screen.getByRole('button', { name: '重新加载' }))
    expect(onRetry).toHaveBeenCalledTimes(1)
    expect(mockInitChart).not.toHaveBeenCalled()

    rerender(<Chart title="部门平均分对比" option={SAMPLE_OPTION} error="查询接口超时" loading />)
    expect(screen.getByRole('status', { name: '正在加载图表数据' })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('正常态按需初始化 ECharts、注入主题 CSS 变量并响应亮暗主题切换', async () => {
    render(<Chart title="近 12 个月趋势" option={SAMPLE_OPTION} />)

    await waitFor(() => {
      expect(mockInitChart).toHaveBeenCalledTimes(1)
    })

    const firstInitArgs = mockInitChart.mock.calls[0] as unknown[]
    const initialTheme = firstInitArgs[1] as { color: string[]; textStyle: { color: string } }
    expect(initialTheme.color[0]).toMatch(/^rgb\(4[6-8], 8[3-5], 23[4-6]\)$/)
    expect(initialTheme.textStyle.color).toBe('rgb(18, 18, 18)')

    expect(mockChartInstance.setOption).toHaveBeenCalledWith(
      expect.objectContaining({
        ...SAMPLE_OPTION,
        aria: { enabled: true },
      }),
      { notMerge: true },
    )

    // 切换到暗色主题，触发 MutationObserver 同步刷新图表主题
    await act(async () => {
      setThemeCssVars('dark')
      await Promise.resolve()
    })

    await waitFor(() => {
      expect(mockChartInstance.setTheme).toHaveBeenCalledTimes(1)
    })

    const darkTheme = (mockChartInstance.setTheme.mock.calls[0] as unknown[])[0] as {
      color: string[]
      textStyle: { color: string }
    }
    expect(darkTheme.color[0]).not.toBe(initialTheme.color[0])
    expect(darkTheme.textStyle.color).toBe('rgb(232, 232, 232)')
  })

  it('容器尺寸变化时通过 ResizeObserver 自适应重绘，卸载时销毁实例', async () => {
    const { unmount } = render(<Chart option={SAMPLE_OPTION} />)

    await waitFor(() => {
      expect(mockInitChart).toHaveBeenCalledTimes(1)
    })

    expect(resizeCallbacks.length).toBeGreaterThan(0)
    act(() => {
      for (const cb of resizeCallbacks) {
        cb([], {} as ResizeObserver)
      }
    })
    expect(mockChartInstance.resize).toHaveBeenCalledTimes(1)

    unmount()
    expect(mockChartInstance.dispose).toHaveBeenCalledTimes(1)
  })
})
