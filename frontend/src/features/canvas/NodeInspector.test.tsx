import { act, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { DatasetItem } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { NodeInspector } from './NodeInspector'
import type { Draft } from './model'
import { catalogue } from './schema'

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)

const wideDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000701',
  name: '宽表部门数据',
  kind: 'departments',
  version: 1,
  columns: {
    col_1: 'dimension',
    col_2: 'dimension',
    col_3: 'dimension',
    col_4: 'dimension',
    col_5: 'dimension',
    col_6: 'dimension',
    amount: 'measure',
  },
  group_by: ['col_1', 'col_2', 'col_3', 'col_4', 'col_5', 'col_6'],
  filterable: ['col_1', 'col_2', 'col_3', 'col_4', 'col_5', 'col_6', 'amount'],
  person_related: false,
  can_edit: true,
}

describe('NodeInspector 非模态右侧属性面板', () => {
  it('未选中节点时展示画布概要，问题页签支持点击定位问题节点', async () => {
    const user = userEvent.setup()
    const onLocateNode = vi.fn()
    const draft: Draft = {
      selected: '',
      parameters: [{ name: 'dept', kind: 'dimension' }],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: wideDataset.id } },
          { id: 'step_2', type: 'filter', config_version: 1, config: { column: 'col_1', op: 'eq' } },
        ],
        edges: [],
      },
    }

    render(
      <NodeInspector
        specs={specs}
        draft={draft}
        datasets={[wideDataset]}
        schema={{}}
        results={{}}
        issues={[{ node_id: 'step_2', port: 'main', code: 'required_input' }]}
        editable
        busy={false}
        onCommit={vi.fn()}
        onOpenModal={vi.fn()}
        onLocateNode={onLocateNode}
        onCollapse={vi.fn()}
      />,
    )

    expect(screen.getByText('未保存的新画布')).toBeVisible()
    expect(screen.getByText('宽表部门数据')).toBeVisible()
    expect(screen.getByText(/dept · 维度文本/)).toBeVisible()

    // 切换到问题页签并点击定位
    await user.click(screen.getByRole('tab', { name: /问题/ }))
    const list = screen.getByRole('list', { name: '画布校验问题列表' })
    await user.click(within(list).getByRole('button', { name: /筛选 1/ }))
    expect(onLocateNode).toHaveBeenCalledWith('step_2')
  })

  it('选中节点支持防抖编辑自定义别名、搜索宽表上游字段与展开代码工作室', () => {
    const onCommit = vi.fn()
    const onOpenModal = vi.fn()
    const onToast = vi.fn()

    const draft: Draft = {
      selected: 'step_sql',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: wideDataset.id } },
          {
            id: 'step_sql',
            type: 'sql',
            config_version: 1,
            config: { sql: 'SELECT col_1 FROM dataset', code_source: 'user' },
          },
        ],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'step_sql', target_port: 'main', ordinal: 0 },
        ],
      },
    }

    render(
      <NodeInspector
        specs={specs}
        draft={draft}
        datasets={[wideDataset]}
        schema={{}}
        results={{}}
        issues={[]}
        editable
        busy={false}
        onCommit={onCommit}
        onOpenModal={onOpenModal}
        onLocateNode={vi.fn()}
        onCollapse={vi.fn()}
        onToast={onToast}
      />,
    )

    // 可搜索上游字段胶囊
    const fieldSearch = screen.getByRole('textbox', { name: '搜索上游字段' })
    fireEvent.change(fieldSearch, { target: { value: 'amount' } })
    expect(screen.getByRole('button', { name: 'amount' })).toBeVisible()
    expect(screen.queryByRole('button', { name: 'col_1' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'amount' }))
    expect(onToast).toHaveBeenCalledWith('已复制字段名「amount」')

    // 展开代码工作室弹窗
    fireEvent.click(screen.getByRole('button', { name: '代码工作室' }))
    expect(onOpenModal).toHaveBeenCalledTimes(1)

    // 修改节点自定义别名（防抖 400ms 写入草稿）
    vi.useFakeTimers()
    try {
      const aliasInput = screen.getByRole('textbox', { name: '节点别名' })
      fireEvent.change(aliasInput, { target: { value: 'Q4 汇总 SQL' } })
      expect(onCommit).not.toHaveBeenCalled()
      act(() => {
        vi.advanceTimersByTime(450)
      })
      expect(onCommit).toHaveBeenCalledTimes(1)
      const committed = onCommit.mock.calls[0]?.[0] as Draft
      expect(committed.plan.nodes.find((n) => n.id === 'step_sql')?.label).toBe('Q4 汇总 SQL')
    } finally {
      vi.useRealTimers()
    }
  })
})
