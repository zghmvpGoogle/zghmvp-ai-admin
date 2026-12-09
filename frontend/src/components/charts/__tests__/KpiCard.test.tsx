import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { KpiCard } from '@/components/charts/KpiCard'
import { Sparkline } from '@/components/charts/Sparkline'

describe('<KpiCard> 统一 KPI 指标卡', () => {
  it('展示指标名称、经 lib/format.ts 格式化的大号 tabular-nums 数值、单位与辅助说明', () => {
    render(<KpiCard label="参评人数" value={1248} unit="人" description="基于当前生效计算批次" />)

    expect(screen.getByText('参评人数')).toBeInTheDocument()
    const valueEl = screen.getByText('1,248')
    expect(valueEl).toHaveClass('tabular-nums')
    expect(screen.getByText('人')).toBeInTheDocument()
    expect(screen.getByText('基于当前生效计算批次')).toBeInTheDocument()
  })

  it('按百分比/数值格式展示环比涨跌，携带语义色、图标与无障碍方向文案，并支持反向语义', () => {
    const { rerender } = render(
      <KpiCard
        label="平均分"
        value={87.65}
        unit="分"
        formatOptions={{ maximumFractionDigits: 2 }}
        delta={{ value: 0.052, label: '较上月' }}
      />,
    )

    expect(screen.getByText('87.65')).toBeInTheDocument()
    const positiveDelta = screen.getByText('+5.2%')
    expect(positiveDelta.closest('[data-trend-tone="positive"]')).toHaveClass('text-success-soft-foreground')
    expect(screen.getByText('较上月')).toBeInTheDocument()
    expect(screen.getByText('上升')).toHaveClass('sr-only')

    rerender(
      <KpiCard
        label="平均分"
        value={82.1}
        unit="分"
        delta={{ value: -2.4, format: 'number', unit: '分', label: '较上月' }}
      />,
    )
    const negativeDelta = screen.getByText('-2.4 分')
    expect(negativeDelta.closest('[data-trend-tone="negative"]')).toHaveClass('text-danger-soft-foreground')
    expect(screen.getByText('下降')).toHaveClass('sr-only')

    rerender(<KpiCard label="异常人次" value={3} unit="人" delta={{ value: -0.25, invertPolarity: true }} />)
    const invertedDelta = screen.getByText('-25%')
    expect(invertedDelta.closest('[data-trend-tone="positive"]')).toHaveClass('text-success-soft-foreground')

    rerender(<KpiCard label="中位数" value={85} delta={{ value: 0 }} />)
    const flatDelta = screen.getByText('0%')
    expect(flatDelta.closest('[data-trend-tone="neutral"]')).toHaveClass('text-muted')
    expect(screen.getByText('持平')).toHaveClass('sr-only')
  })

  it('数值为 null / undefined / NaN 时渲染统一空态占位符', () => {
    const { rerender } = render(<KpiCard label="最高分" value={null} unit="分" />)
    expect(screen.getByText('—')).toBeInTheDocument()
    expect(screen.queryByText('分')).not.toBeInTheDocument()

    rerender(<KpiCard label="最低分" value={Number.NaN} emptyText="暂无" />)
    expect(screen.getByText('暂无')).toBeInTheDocument()
  })

  it('加载态渲染 Skeleton 占位且暴露 status 语义，错误态展示提示与重试按钮', async () => {
    const user = userEvent.setup()
    const onRetry = vi.fn()
    const { rerender } = render(<KpiCard label="平均分" value={88} loading />)

    expect(screen.getByRole('status', { name: '正在加载平均分' })).toBeInTheDocument()
    expect(screen.queryByText('88')).not.toBeInTheDocument()

    rerender(<KpiCard label="平均分" value={null} error="统计服务暂不可用" onRetry={onRetry} />)
    expect(screen.getByRole('alert')).toHaveTextContent('统计服务暂不可用')
    await user.click(screen.getByRole('button', { name: '重新加载' }))
    expect(onRetry).toHaveBeenCalledTimes(1)
  })

  it('支持在指标卡中嵌入纯 SVG Sparkline', () => {
    render(
      <KpiCard
        label="近 6 月平均分"
        value={89.4}
        unit="分"
        sparkline={<Sparkline data={[81, 83, 86, 85, 88, 89.4]} unit="分" />}
      />,
    )

    expect(screen.getByRole('img', { name: /近 6 期趋势/ })).toBeInTheDocument()
  })
})
