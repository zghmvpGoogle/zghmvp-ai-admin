import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { NodeResult } from '@/api/generated/model'
import { ResultPanel } from './ResultPanel'

const result: NodeResult = {
  node_id: 'out',
  columns: { metric: 'Float64' },
  dimensions: [],
  rows: [{ metric: 12345 }],
  suppressed: false,
  schema_only: false,
  protected_display: null,
  small_groups: 0,
  min_group_size: 5,
}
const node = { id: 'out', type: 'output' } as const

describe('画布结果展示边界', () => {
  it('三种展示均先处理小样本保护，不把任何数值传入图表', async () => {
    const user = userEvent.setup()
    const { container } = render(
      <ResultPanel
        node={node}
        result={{ ...result, small_groups: 2, suppressed: true, protected_display: '—' }}
        personal={false}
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
    const { container } = render(<ResultPanel node={node} result={result} personal disabled={false} run={vi.fn()} />)
    expect(screen.getByText('metric · Float64')).toBeVisible()
    expect(container.querySelector('table')).toBeNull()
    expect(container.textContent).not.toContain('12,345')
    expect(screen.queryByRole('button', { name: '图表' })).toBeNull()
  })
})
