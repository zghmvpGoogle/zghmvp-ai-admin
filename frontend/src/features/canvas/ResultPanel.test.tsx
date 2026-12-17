import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { NodeResult } from '@/api/generated/model'
import { PivotTable, pivotIssue } from '@/components/charts/PivotTable'
import { ResultPanel } from './ResultPanel'

const result: NodeResult = {
  node_id: 'out',
  port: 'output',
  columns: { metric: 'Float64' },
  dimensions: [],
  rows: [{ metric: 12345 }],
  suppressed: false,
  schema_only: false,
  protected_display: null,
  small_groups: 0,
  min_group_size: 5,
}
const node = { id: 'out', type: 'output', config_version: 1, config: {} } as const

const groupedResult: NodeResult = {
  ...result,
  columns: { department: 'String', month: 'String', metric: 'Float64' },
  dimensions: ['department', 'month'],
  rows: [
    { department: '一部', month: '五月', metric: 17 },
    { department: '一部', month: '六月', metric: 29 },
    { department: '二部', month: '五月', metric: 43 },
  ],
}
const repeated = { ...groupedResult, rows: [...groupedResult.rows, { department: '一部', month: '五月', metric: 73 }] }

describe('画布结果展示边界', () => {
  it.each([
    { grouped: false, data: groupedResult, message: '请先添加分组汇总' },
    { grouped: true, data: repeated, message: '多行数据对应同一透视单元格' },
  ])('禁用无效的默认透视并在原表保留每行，组件单独使用也拒绝绘制 · $message', ({ grouped, data, message }) => {
    const { rerender } = render(
      <ResultPanel
        node={{ ...node, config: { display: 'pivot' } }}
        result={data}
        personal={false}
        grouped={grouped}
        disabled={false}
        run={vi.fn()}
      />,
    )
    expect(screen.getByRole('button', { name: '透视表' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '表格' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getAllByRole('row')).toHaveLength(data.rows.length + 1)
    expect(screen.getByRole('status')).toHaveTextContent(message)
    expect(screen.queryByLabelText('透视表结果')).toBeNull()
    rerender(<PivotTable result={data} grouped={grouped} />)
    expect(screen.getByRole('status')).toHaveTextContent(message)
    expect(screen.queryByLabelText('透视表结果')).toBeNull()
  })
  it('按完整行列组合判重，无维度时只允许单行总计', () => {
    expect(pivotIssue(groupedResult, true)).toBeUndefined()
    expect(pivotIssue(result, true)).toBeUndefined()
    expect(pivotIssue({ ...result, rows: [{ metric: 1 }, { metric: 2 }] }, true)).toContain('同一透视单元格')
  })
  it.each([
    [null, '—'],
    [1, '1'],
    [true, '是'],
  ] as const)('按 S2 的维度文本判重 · %s 与 %s', (first, second) => {
    const rows = [
      { department: first, metric: 11 },
      { department: second, metric: 17 },
    ]
    expect(pivotIssue({ ...groupedResult, dimensions: ['department'], rows }, true)).toContain('同一透视单元格')
  })
  it('跨页重复不允许透视，仍可在第二页查看对应数值', async () => {
    const user = userEvent.setup()
    const rows = Array.from({ length: 51 }, (_, i) => ({ department: String(i % 50), month: '五月', metric: 100 + i }))
    render(
      <ResultPanel
        node={node}
        result={{ ...groupedResult, rows }}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    expect(screen.getByRole('button', { name: '透视表' })).toBeDisabled()
    expect(screen.getByText('100')).toBeVisible()
    await user.click(screen.getByText('下一页'))
    expect(screen.getByText('150')).toBeVisible()
  })
  it('空结果只提示无数据', () => {
    render(
      <ResultPanel
        node={node}
        result={{ ...result, rows: [] }}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    expect(screen.getByRole('status')).toHaveTextContent('无数据')
    expect(screen.queryByText(/已隐藏/)).toBeNull()
    expect(screen.queryByRole('table')).toBeNull()
  })
  it('同名部门的标签在表格和透视中可区分', () => {
    const rows = ['销售部（华东区）', '销售部（华西区）'].map((department_name) => ({ department_name, people: 5 }))
    const data = {
      ...result,
      columns: { department_name: 'String', people: 'Int64' },
      dimensions: ['department_name'],
      rows,
    }
    render(<ResultPanel node={node} result={data} personal={false} grouped disabled={false} run={vi.fn()} />)
    for (const row of rows) expect(screen.getByText(row.department_name)).toBeVisible()
    expect(screen.getAllByText('5')).toHaveLength(2)
    expect(pivotIssue(data, true)).toBeUndefined()
  })
  it('三种展示均先处理小样本保护，不把任何数值传入图表', async () => {
    const user = userEvent.setup()
    const { container } = render(
      <ResultPanel
        node={node}
        result={{ ...result, small_groups: 2, suppressed: true, protected_display: '—' }}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    for (const name of ['图表', '透视表', '表格']) {
      await user.click(screen.getByRole('button', { name }))
      expect(screen.getByRole('status')).toHaveTextContent('2 个分组人数不足 5，已隐藏')
      expect(screen.getByRole('status')).toHaveTextContent('—')
      expect(container.querySelector('canvas,table')).toBeNull()
      expect(container.textContent).not.toContain('12,345')
    }
  })
  it('涉人汇总前只显示结构，即使返回体误含明细也不渲染', () => {
    const { container } = render(
      <ResultPanel node={node} result={result} personal grouped={false} disabled={false} run={vi.fn()} />,
    )
    expect(screen.getByText('metric · 小数')).toBeVisible()
    expect(container.querySelector('table')).toBeNull()
    expect(container.textContent).not.toContain('12,345')
    expect(screen.queryByRole('button', { name: '图表' })).toBeNull()
  })
  it('结果行数变少时自动回退到合法页码，不渲染空白页', async () => {
    const user = userEvent.setup()
    const manyRows = Array.from({ length: 55 }, (_, i) => ({
      department: `部门${String(i + 1)}`,
      month: '五月',
      metric: i + 1,
    }))
    const fewRows = Array.from({ length: 3 }, (_, i) => ({
      department: `新部门${String(i + 1)}`,
      month: '六月',
      metric: i + 10,
    }))
    const { rerender } = render(
      <ResultPanel
        node={node}
        result={{ ...groupedResult, rows: manyRows }}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    await user.click(screen.getByText('下一页'))
    expect(screen.getByText('部门51')).toBeVisible()
    rerender(
      <ResultPanel
        node={node}
        result={{ ...groupedResult, rows: fewRows }}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    expect(screen.getByText('新部门1')).toBeVisible()
    expect(screen.getByText('新部门3')).toBeVisible()
    expect(screen.queryByText('下一页')).toBeNull()
    // 后续结果再次变多时停留在已校正的合法第一页，不跳回旧页码。
    rerender(
      <ResultPanel
        node={node}
        result={{ ...groupedResult, rows: manyRows }}
        personal={false}
        grouped
        disabled={false}
        run={vi.fn()}
      />,
    )
    expect(screen.getByText('部门1')).toBeVisible()
  })

  it('节点状态准确区分超时、资源超限、隔离异常与一般运行失败', () => {
    const cases = [
      {
        error_code: 'ANALYSIS_TIMEOUT' as const,
        badge: '超时',
        message: '运行超时，请缩小范围后重试。',
      },
      {
        error_code: 'ANALYSIS_LIMIT' as const,
        badge: '超限',
        message: '超出分析资源限制，请减少输入列或缩小计算范围后重试。',
      },
      {
        error_code: 'ANALYSIS_ISOLATION' as const,
        badge: '隔离异常',
        message: '无法建立分析隔离执行环境，请联系管理员检查运行环境。',
      },
      {
        error_code: 'INTERNAL_ERROR' as const,
        badge: '失败',
        message: '运行失败，请检查节点配置后重试。',
      },
    ]
    for (const item of cases) {
      const { rerender, unmount } = render(
        <ResultPanel
          node={node}
          result={groupedResult}
          personal={false}
          grouped
          disabled={false}
          run={vi.fn()}
          status={{ node_id: node.id, state: 'failed', duration_ms: 120, error_code: item.error_code }}
          allProgress={[{ node_id: node.id, state: 'failed', duration_ms: 120, error_code: item.error_code }]}
          view="数据"
        />,
      )
      expect(screen.getByText(item.message)).toBeVisible()
      rerender(
        <ResultPanel
          node={node}
          result={groupedResult}
          personal={false}
          grouped
          disabled={false}
          run={vi.fn()}
          status={{ node_id: node.id, state: 'failed', duration_ms: 120, error_code: item.error_code }}
          allProgress={[{ node_id: node.id, state: 'failed', duration_ms: 120, error_code: item.error_code }]}
          view="日志"
        />,
      )
      expect(screen.getByText(item.badge)).toBeVisible()
      unmount()
    }
  })
})
