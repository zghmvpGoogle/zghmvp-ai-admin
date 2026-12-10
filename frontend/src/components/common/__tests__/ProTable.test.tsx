import { fireEvent, render, screen, within } from '@testing-library/react'

import { ProRowActions } from '@/components/common/ProChip'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'

interface StickyRow {
  id: string
  code: string
  name: string
  danger?: boolean
}

const ROWS: readonly StickyRow[] = [
  { id: 'r1', code: 'EMP-001', name: '张一' },
  { id: 'r2', code: 'EMP-002', name: '李二', danger: true },
]

function mockHorizontalMetrics(
  el: HTMLElement,
  metrics: { clientWidth: number; scrollWidth: number; scrollLeft: number },
) {
  Object.defineProperty(el, 'clientWidth', { configurable: true, get: () => metrics.clientWidth })
  Object.defineProperty(el, 'scrollWidth', { configurable: true, get: () => metrics.scrollWidth })
  Object.defineProperty(el, 'scrollLeft', {
    configurable: true,
    get: () => metrics.scrollLeft,
    set: (val: number) => {
      metrics.scrollLeft = val
    },
  })
}

describe('ProTable 固定列（fixed: right / left）、单行操作栏与横向滚动阴影', () => {
  test('id="actions" 默认右侧固定且显式 fixed="right" 在表头、普通行、选中行、危险行均渲染不透明 sticky 样式', () => {
    const columns: readonly ProTableColumn<StickyRow>[] = [
      {
        id: 'code',
        header: '编码',
        isRowHeader: true,
        fixed: 'left',
        cell: (row) => row.code,
      },
      {
        id: 'name',
        header: '姓名',
        cell: (row) => row.name,
      },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: () => (
          <ProRowActions
            items={[
              { key: 'detail', label: '详情', onPress: () => {} },
              { key: 'edit', label: '编辑', onPress: () => {} },
              { key: 'delete', label: '删除', tone: 'danger', onPress: () => {} },
            ]}
          />
        ),
      },
    ]

    render(
      <ProTable
        title="员工测试表"
        ariaLabel="员工测试表"
        columns={columns}
        data={ROWS}
        getRowId={(row) => row.id}
        activeRowId="r1"
        getRowTone={(row) => (row.danger ? 'danger' : 'default')}
      />,
    )

    const grid = screen.getByRole('grid', { name: '员工测试表' })
    expect(grid.className).toContain('border-separate')
    expect(grid.className).toContain('border-spacing-0')

    // 左侧固定列表头
    const leftTh = within(grid).getByRole('columnheader', { name: '编码' })
    expect(leftTh.className).toContain('sticky')
    expect(leftTh.className).toContain('left-0')
    expect(leftTh).toHaveAttribute('data-sticky-edge', 'left')

    // 右侧固定操作列表头
    const actionTh = within(grid).getByRole('columnheader', { name: '操作' })
    expect(actionTh.className).toContain('sticky')
    expect(actionTh.className).toContain('right-0')
    expect(actionTh.className).toContain('z-20')
    expect(actionTh.className).toContain('bg-surface-secondary')
    expect(actionTh.className).toContain('whitespace-nowrap')
    expect(actionTh).toHaveAttribute('data-sticky-edge', 'right')

    // 选中行操作列使用不透明 bg-accent-soft
    const firstRow = within(grid).getByRole('row', { name: 'EMP-001' })
    const firstRowCells = within(firstRow).getAllByRole('gridcell')
    const firstActionTd = firstRowCells.at(-1)
    expect(firstActionTd).toBeDefined()
    expect(firstActionTd?.className).toContain('sticky')
    expect(firstActionTd?.className).toContain('right-0')
    expect(firstActionTd?.className).toContain('z-10')
    expect(firstActionTd?.className).toContain('bg-accent-soft')
    expect(firstActionTd?.className).toContain('whitespace-nowrap')
    expect(firstActionTd).toHaveAttribute('data-sticky-edge', 'right')

    // 危险行操作列使用不透明 bg-danger-soft
    const secondRow = within(grid).getByRole('row', { name: 'EMP-002' })
    const secondRowCells = within(secondRow).getAllByRole('gridcell')
    const secondActionTd = secondRowCells.at(-1)
    expect(secondActionTd?.className).toContain('bg-danger-soft')
  })

  test('普通行操作列渲染不透明 bg-surface + group-hover/tr:bg-surface-secondary，且 ProRowActions 严禁换行', () => {
    const columns: readonly ProTableColumn<StickyRow>[] = [
      { id: 'code', header: '编码', isRowHeader: true, cell: (row) => row.code },
      {
        id: 'actions',
        header: '操作',
        cell: () => (
          <ProRowActions
            items={[
              { key: 'a', label: '查看进度', onPress: () => {} },
              { key: 'b', label: '改套餐', onPress: () => {} },
              { key: 'c', label: '改到期', onPress: () => {} },
              { key: 'd', label: '停用', tone: 'danger', onPress: () => {} },
            ]}
          />
        ),
      },
    ]

    render(
      <ProTable
        title="默认固定测试"
        ariaLabel="默认固定测试"
        columns={columns}
        data={ROWS.slice(0, 1)}
        getRowId={(r) => r.id}
      />,
    )

    const grid = screen.getByRole('grid', { name: '默认固定测试' })
    const row = within(grid).getByRole('row', { name: 'EMP-001' })
    expect(row.className).toContain('group/tr')

    const actionTd = within(row).getAllByRole('gridcell').at(-1)
    expect(actionTd?.className).toContain('sticky')
    expect(actionTd?.className).toContain('right-0')
    expect(actionTd?.className).toContain('bg-surface')
    expect(actionTd?.className).toContain('group-hover/tr:bg-surface-secondary')

    const actionsStrip = actionTd?.firstElementChild
    expect(actionsStrip?.className).toContain('flex-nowrap')
    expect(actionsStrip?.className).toContain('whitespace-nowrap')
    expect(actionsStrip?.className).not.toContain('flex-wrap')

    const buttons = within(row).getAllByRole('button')
    expect(buttons).toHaveLength(4)
    for (const btn of buttons) {
      expect(btn.className).toContain('shrink-0')
      expect(btn.className).toContain('whitespace-nowrap')
    }
  })

  test('显式设置 fixed={false} 时允许取消 actions 列的右侧固定', () => {
    const columns: readonly ProTableColumn<StickyRow>[] = [
      { id: 'code', header: '编码', isRowHeader: true, cell: (row) => row.code },
      { id: 'actions', header: '操作', fixed: false, cell: () => <span>无固定</span> },
    ]

    render(
      <ProTable
        title="取消固定测试"
        ariaLabel="取消固定测试"
        columns={columns}
        data={ROWS.slice(0, 1)}
        getRowId={(r) => r.id}
      />,
    )

    const grid = screen.getByRole('grid', { name: '取消固定测试' })
    const actionTh = within(grid).getByRole('columnheader', { name: '操作' })
    expect(actionTh.className).not.toContain('sticky')
    expect(actionTh).not.toHaveAttribute('data-sticky-edge')
  })

  test('横向滚动容器根据溢出与 scrollLeft 实时切换 data-ping-left 与 data-ping-right', () => {
    const columns: readonly ProTableColumn<StickyRow>[] = [
      { id: 'code', header: '编码', isRowHeader: true, cell: (row) => row.code },
      {
        id: 'actions',
        header: '操作',
        fixed: 'right',
        cell: () => <ProRowActions items={[{ key: 'e', label: '编辑', onPress: () => {} }]} />,
      },
    ]

    const { container } = render(
      <ProTable title="滚动阴影测试" ariaLabel="滚动阴影测试" columns={columns} data={ROWS} getRowId={(r) => r.id} />,
    )

    const scrollContainer = container.querySelector<HTMLDivElement>('[data-table-scroll="true"]')
    expect(scrollContainer).not.toBeNull()
    if (!scrollContainer) return

    const metrics = { clientWidth: 400, scrollWidth: 900, scrollLeft: 0 }
    mockHorizontalMetrics(scrollContainer, metrics)

    // 初始位于最左侧且存在右侧溢出
    fireEvent.scroll(scrollContainer)
    expect(scrollContainer).toHaveAttribute('data-ping-left', 'false')
    expect(scrollContainer).toHaveAttribute('data-ping-right', 'true')

    // 滚动到中间位置：左右均存在隐藏列
    metrics.scrollLeft = 200
    fireEvent.scroll(scrollContainer)
    expect(scrollContainer).toHaveAttribute('data-ping-left', 'true')
    expect(scrollContainer).toHaveAttribute('data-ping-right', 'true')

    // 滚动到最右侧：右侧阴影消失
    metrics.scrollLeft = 500
    fireEvent.scroll(scrollContainer)
    expect(scrollContainer).toHaveAttribute('data-ping-left', 'true')
    expect(scrollContainer).toHaveAttribute('data-ping-right', 'false')

    // 无横向溢出时左右阴影均为 false
    metrics.clientWidth = 900
    metrics.scrollWidth = 900
    metrics.scrollLeft = 0
    fireEvent.scroll(scrollContainer)
    expect(scrollContainer).toHaveAttribute('data-ping-left', 'false')
    expect(scrollContainer).toHaveAttribute('data-ping-right', 'false')
  })
})

describe('ProTable 父组件重渲染时单元格保持挂载（#234）', () => {
  test('内联 getRowId 每次渲染都是新函数时，操作按钮节点不被卸载重挂，按压不会被重渲染打断', () => {
    const columns: readonly ProTableColumn<StickyRow>[] = [
      { id: 'code', header: '编码', isRowHeader: true, cell: (row) => row.code },
      {
        id: 'actions',
        header: '操作',
        cell: (row) => <ProRowActions items={[{ key: 'detail', label: `详情 ${row.code}`, onPress: () => {} }]} />,
      },
    ]
    const renderTable = (activeRowId: string) => (
      <ProTable
        title="重渲染测试"
        ariaLabel="重渲染测试"
        columns={columns}
        data={ROWS}
        getRowId={(row) => row.id}
        activeRowId={activeRowId}
      />
    )

    const { rerender } = render(renderTable('r1'))
    const before = screen.getByRole('button', { name: '详情 EMP-001' })

    rerender(renderTable('r2'))

    const after = screen.getByRole('button', { name: '详情 EMP-001' })
    expect(after).toBe(before)
    expect(before.isConnected).toBe(true)
  })
})
