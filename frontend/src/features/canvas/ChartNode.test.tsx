import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { ChartConfig, NodeResult } from '@/api/generated/model'
import { Chart } from '@/components/charts/Chart'
import { InsightButton } from './InsightButton'
import { computeFiveNumberSummary, ResultPanel } from './ResultPanel'

vi.mock('@/components/charts/Chart', () => ({ Chart: vi.fn(() => <div>已绘图</div>) }))
vi.mock('./extendedCharts', () => ({ registerExtendedCharts: vi.fn() }))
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

  it('扩展图表：散点图（scatter）按两个数值列绘制数值坐标点', async () => {
    vi.mocked(Chart).mockClear()
    render(
      <ResultPanel
        node={{
          id: 'chart_scatter',
          type: 'chart',
          config_version: 1,
          config: { chart_type: 'scatter', axis: 'department', measures: ['sales', 'cost'] },
        }}
        result={result}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    await waitFor(() => {
      expect(screen.getByText('已绘图')).toBeVisible()
    })
    const lastCall = vi.mocked(Chart).mock.lastCall?.[0]
    expect(lastCall?.ariaLabel).toContain('散点图')
    expect(lastCall?.option).toMatchObject({
      xAxis: { type: 'value', name: 'sales' },
      yAxis: { type: 'value', name: 'cost' },
      series: [{ type: 'scatter' }],
    })
  })

  it('扩展图表：二维矩阵热力图（heatmap）绝不含地图或经纬度配置', async () => {
    vi.mocked(Chart).mockClear()
    render(
      <ResultPanel
        node={{
          id: 'chart_heat',
          type: 'chart',
          config_version: 1,
          config: { chart_type: 'heatmap', axis: 'department', measures: ['sales'] },
        }}
        result={result}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    await waitFor(() => {
      expect(screen.getByText('已绘图')).toBeVisible()
    })
    const lastCall = vi.mocked(Chart).mock.lastCall?.[0]
    expect(lastCall?.ariaLabel).toContain('热力矩阵图')
    expect(lastCall?.option).toMatchObject({
      xAxis: { type: 'category' },
      yAxis: { type: 'category' },
      visualMap: { calculable: true },
      series: [{ type: 'heatmap' }],
    })
    expect(lastCall?.option).not.toHaveProperty('geo')
    expect(lastCall?.option).not.toHaveProperty('map')
  })

  it('扩展图表：漏斗图（funnel）与箱线图（boxplot）正确渲染并校验负值与五数概括', async () => {
    expect(computeFiveNumberSummary([10, 20, 30, 40, 50])).toEqual([10, 20, 30, 40, 50])
    expect(computeFiveNumberSummary([])).toBeNull()

    vi.mocked(Chart).mockClear()
    const { rerender } = render(panel('funnel'))
    await waitFor(() => {
      expect(screen.getByText('已绘图')).toBeVisible()
    })
    expect(vi.mocked(Chart).mock.lastCall?.[0].option).toMatchObject({
      series: [{ type: 'funnel', sort: 'descending' }],
    })

    // 漏斗图含负值时拒绝绘图
    rerender(panel('funnel', { ...result, rows: [{ department: '一部', month: '五月', sales: -5, cost: 1 }] }))
    expect(screen.getByRole('status')).toHaveTextContent('非负')

    vi.mocked(Chart).mockClear()
    const boxplotData: NodeResult = {
      ...result,
      rows: [
        { department: '一部', month: '五月', sales: 10, cost: 2 },
        { department: '一部', month: '六月', sales: 20, cost: 3 },
        { department: '一部', month: '七月', sales: 30, cost: 4 },
        { department: '二部', month: '五月', sales: 50, cost: 6 },
      ],
    }
    rerender(
      <ResultPanel
        node={{
          id: 'chart_box',
          type: 'chart',
          config_version: 1,
          config: { chart_type: 'boxplot', axis: 'department', measures: ['sales'] },
        }}
        result={boxplotData}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    await waitFor(() => {
      expect(vi.mocked(Chart).mock.lastCall?.[0].ariaLabel).toContain('箱线图')
    })
    expect(vi.mocked(Chart).mock.lastCall?.[0].option).toMatchObject({
      xAxis: { type: 'category', data: ['一部', '二部'] },
      series: [{ type: 'boxplot' }],
    })
  })

  it('扩展图表：指标卡（kpi）直接展示汇总数值并支持切换至数据表', async () => {
    const user = userEvent.setup()
    render(panel('kpi'))
    expect(screen.getByTestId('chart-kpi-view')).toBeVisible()
    expect(screen.getByTestId('chart-kpi-view')).toHaveTextContent('sales')
    expect(screen.getByTestId('chart-kpi-view')).toHaveTextContent('11')
    expect(screen.getByTestId('chart-kpi-view')).toHaveTextContent('29')
    await user.click(screen.getByRole('button', { name: '查看数据表' }))
    expect(screen.getByText('一部')).toBeVisible()
    await user.click(screen.getByRole('button', { name: '返回图表' }))
    expect(screen.getByTestId('chart-kpi-view')).toBeVisible()
  })

  it.each(['scatter', 'heatmap', 'funnel', 'boxplot', 'kpi'] as const)(
    '扩展图表 %s 严格遵守小样本抑制与仅汇总渲染护栏',
    (type) => {
      vi.mocked(Chart).mockClear()
      const { rerender, container } = render(panel(type, { ...result, suppressed: true, small_groups: 3 }))
      expect(screen.getByRole('status')).toHaveTextContent('3 个分组人数不足 8，已隐藏')
      expect(container.textContent).not.toMatch(/sales|一部|11|查看数据表/)
      rerender(panel(type, result, false))
      expect(screen.getByRole('status')).toHaveTextContent('只能展示汇总')
      expect(Chart).not.toHaveBeenCalled()
    },
  )
})
