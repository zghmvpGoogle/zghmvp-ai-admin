import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { ChartConfig, NodeResult } from '@/api/generated/model'
import { Chart } from '@/components/charts/Chart'
import { InsightButton } from './InsightButton'
import { ResultPanel } from './ResultPanel'

vi.mock('@/components/charts/Chart', () => ({ Chart: vi.fn(() => <div>已绘图</div>) }))
const result: NodeResult = {
  node_id: 'chart',
  port: 'output',
  columns: { department: 'String', month: 'String', sales: 'Float64', cost: 'Float64' },
  dimensions: ['department', 'month'],
  rows: [
    { department: '一部', month: '五月', sales: 11, cost: 6 },
    { department: '二部', month: '五月', sales: 29, cost: 7 },
  ],
  suppressed: false,
  schema_only: false,
  protected_display: null,
  small_groups: 0,
  min_group_size: 8,
}
function panel(type: ChartConfig['chart_type'], data = result, grouped = true) {
  return (
    <ResultPanel
      node={{
        id: 'chart',
        type: 'chart',
        config_version: 1,
        config: { chart_type: type, axis: 'month', measures: ['sales'] },
      }}
      result={data}
      personal={false}
      grouped={grouped}
      disabled={false}
      run={vi.fn()}
    />
  )
}

describe('图表与洞察', () => {
  it.each(['bar', 'line'] as const)('按选定维度和度量绘制 %s，原表保留全部获准列', async (type) => {
    const user = userEvent.setup()
    render(panel(type))
    const label = `汇总${type === 'line' ? '折线' : '柱状'}图 · sales`
    expect(vi.mocked(Chart).mock.lastCall?.[0].ariaLabel).toBe(label)
    expect(vi.mocked(Chart).mock.lastCall?.[0].option).toMatchObject({
      aria: { enabled: true, label: { description: label } },
      legend: { data: ['sales'] },
      xAxis: { data: ['五月 · 一部', '五月 · 二部'] },
      series: [{ type, name: 'sales', data: [11, 29] }],
    })
    await user.click(screen.getByRole('button', { name: '查看数据表' }))
    expect(screen.getByText('cost')).toBeVisible()
    expect(screen.getByText('二部')).toBeVisible()
    await user.click(screen.getByRole('button', { name: '返回图表' }))
    expect(screen.getByText('已绘图')).toBeVisible()
  })
  it('饼图使用可见分组图例，拒绝用负值生成占比', () => {
    const { rerender } = render(panel('pie'))
    expect(vi.mocked(Chart).mock.lastCall?.[0].option).toMatchObject({
      aria: { enabled: true, label: { description: '汇总饼图 · sales' } },
      legend: { data: ['五月 · 一部', '五月 · 二部'] },
      series: [
        {
          type: 'pie',
          name: 'sales',
          data: [
            { name: '五月 · 一部', value: 11 },
            { name: '五月 · 二部', value: 29 },
          ],
        },
      ],
    })
    rerender(panel('pie', { ...result, rows: [{ sales: -4 }] }))
    expect(screen.getByRole('status')).toHaveTextContent('非负')
    expect(screen.queryByText('已绘图')).toBeNull()
  })
  it('表格节点只展示配置列', () => {
    render(panel('table'))
    expect(screen.getByText('一部')).toBeVisible()
    expect(screen.getByText('sales')).toBeVisible()
    expect(screen.queryByText('cost')).toBeNull()
  })
  it.each(['bar', 'line', 'pie', 'table'] as const)('%s 隐藏时不传入图例、数值或数据表，也不能用明细绘图', (type) => {
    vi.mocked(Chart).mockClear()
    const { rerender, container } = render(panel(type, { ...result, suppressed: true, small_groups: 2 }))
    expect(screen.getByRole('status')).toHaveTextContent('2 个分组人数不足 8，已隐藏')
    expect(container.textContent).not.toMatch(/sales|一部|11|查看数据表/)
    rerender(panel(type, result, false))
    expect(screen.getByRole('status')).toHaveTextContent('只能展示汇总')
    expect(Chart).not.toHaveBeenCalled()
    expect(screen.queryByRole('table')).toBeNull()
  })
  it('键盘激活服务端洞察，定位统计来源', async () => {
    const jump = vi.fn()
    const user = userEvent.setup()
    render(
      <InsightButton insight={{ text: '二部的销售额最高，为 29', node_ids: ['agg'] }} warning={false} jump={jump} />,
    )
    await user.tab()
    expect(screen.getByRole('button', { name: /定位来源节点，二部/ })).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(jump).toHaveBeenCalledWith('agg')
  })
})
